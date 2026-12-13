#!/usr/bin/env python3
"""Gemini Agent stdio MCP server and persistent background task engine.

Design:
- Uses the Python 3 standard library and the local agx_cli and interactive_support modules.
- Uses newline-delimited JSON-RPC 2.0 over MCP stdio. Stdout contains only JSON-RPC messages.
- Supports both persistent MCP clients and short-lived stdio callers.
    Each async task is stored in a 0600 ledger and runs in a detached subprocess (start_new_session=True).
    The background worker can finish long Carbon Deep Think tasks after the stdio process exits.
- A type-154 action confirmation card moves the task to `needs_approval`.
    Submission requires explicit `user_confirmed=true` from the MCP caller after user approval.
- The MCP server leaves local `@file` paths in prompts untouched.
    This prevents remote content from using prompt injection to read and leak local files.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import agx_cli as ga
import agx_platform
import interactive_support as isup

SERVER_NAME = "agx-mcp"
SERVER_VERSION = "1.0.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

TASK_ID_RE = re.compile(r"^[a-z0-9_-]{8,64}$")
TASK_TTL_SECONDS = 7 * 86400
RELAY_TTL_SECONDS = 30 * 86400
MAX_TIMEOUT_SECONDS = 3600
MIN_TIMEOUT_SECONDS = 30
MAX_WAIT_SECONDS = 25.0

_REDACT_KEYS = tuple(ga.GOOGLE_SESSION_COOKIE_KEYS) + (
    "X-Framework-XSRF-Token", "SNlM0e", "authorization", "cookie", "set-cookie",
    "token", "access_token", "refresh_token", "id_token", "worker_token",
    "api_key", "x-api-key", "password", "client_secret", "raw_preview", "stderr_text",
    "xsrf_token", "csrf_token", "x-goog-api-key", "GEMINI_COOKIE", "AGX_MCP_TOKEN",
)
_SENSITIVE_TEXT_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(k) for k in _REDACT_KEYS) + r""")[\\"']*\s*(?:[:=]|%3[ad])"""
    r"|\b(?:Bearer|SAPISIDHASH|SAPISID1PHASH|SAPISID3PHASH)\s+\S+"
    r"|[?&]at=|://[^/\s]+:[^/\s]+@|_mcp-worker\b|Diagnostic log:",
    re.I,
)


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _redact_diagnostic(text: str, worker_token: str = "") -> str:
    # A single header can contain multiple cookies or quoted, multiline values.
    # Check the entire message before truncation and withhold it as a unit.
    if (worker_token and worker_token in text) or _SENSITIVE_TEXT_RE.search(text):
        return "[REDACTED_CREDENTIAL]"
    return text[:1000]


def _tasks_dir() -> Path:
    d = ga.BASE_DIR / "mcp_tasks"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


_SAFE_SESSION_KEY_RE = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")


def _relays_dir() -> Path:
    d = ga.BASE_DIR / "mcp_relays"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def normalize_relay_session_key(raw_key: str) -> str:
    cleaned = str(raw_key or "").strip()
    if not cleaned:
        return "default"
    if _SAFE_SESSION_KEY_RE.fullmatch(cleaned):
        return cleaned.lower()
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:32]
    return f"s_{digest}"


def _relay_json_path(session_key: str) -> Path:
    sk = normalize_relay_session_key(session_key)
    return _relays_dir() / f"{sk}.json"


def _relay_lock_path(session_key: str) -> Path:
    sk = normalize_relay_session_key(session_key)
    return _relays_dir() / f"{sk}.lock"


@contextmanager
def _relay_flock(session_key: str) -> Iterator[str]:
    sk = normalize_relay_session_key(session_key)
    lp = _relay_lock_path(sk)
    fd = os.open(str(lp), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.chmod(lp, 0o600)
    except OSError:
        pass
    try:
        agx_platform.flock(fd, agx_platform.LOCK_EX)
        yield sk
    finally:
        try:
            agx_platform.flock(fd, agx_platform.LOCK_UN)
        finally:
            os.close(fd)


def _read_relay_unlocked(session_key: str) -> dict[str, Any]:
    sk = normalize_relay_session_key(session_key)
    p = _relay_json_path(sk)
    if p.is_file():
        try:
            loaded = json.loads(ga.read_private(p, "relay:" + p.stem))
            if isinstance(loaded, dict):
                loaded.setdefault("session_key", sk)
                return loaded
        except Exception:  # noqa: BLE001
            pass
    return {
        "session_key": sk,
        "relay_enabled": False,
        "model": "",
        "effort": "",
        "feature_mode": "",
        "transport": "",
        "conversation_id": "",
        "parent_request_id": "",
        "parent_response_id": "",
        "last_task_id": "",
        "subagent_id": "",
        "turn_count": 0,
        "updated_at": "",
    }


def _write_relay_unlocked(session_key: str, data: dict[str, Any]) -> None:
    sk = normalize_relay_session_key(session_key)
    p = _relay_json_path(sk)
    data["session_key"] = sk
    data["updated_at"] = _utc_now_iso()
    _write_ledger(p, data, "relay")


def _write_ledger(p: Path, data: dict[str, Any], kind: str) -> None:
    payload = ga.encode_private(json.dumps(data, ensure_ascii=False) + "\n", kind + ":" + p.stem)
    tmp = p.with_name(f".{p.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)


def _apply_task_to_relay_unlocked(rel: dict[str, Any], task: dict[str, Any]) -> bool:
    """Idempotently merge remote conversation IDs from a finished or paused task into the locked relay ledger."""
    r_gen = str(task.get("relay_generation") or "").strip()
    if r_gen and rel.get("context_generation") and rel.get("context_generation") != r_gen:
        return False
    tid = str(task.get("task_id") or "")
    t_status = str(task.get("status") or "")
    rounds_len = len(task.get("rounds") or [])
    marker = f"{tid}:{rounds_len}:{t_status}" if tid else ""
    changed = False
    if task.get("conversation_id") and rel.get("conversation_id") != str(task["conversation_id"]):
        rel["conversation_id"] = str(task["conversation_id"])
        changed = True
    if task.get("parent_request_id") and rel.get("parent_request_id") != str(task["parent_request_id"]):
        rel["parent_request_id"] = str(task["parent_request_id"])
        changed = True
    if task.get("parent_response_id") and rel.get("parent_response_id") != str(task["parent_response_id"]):
        rel["parent_response_id"] = str(task["parent_response_id"])
        changed = True
    if task.get("model_actual") and rel.get("last_model_actual") != str(task["model_actual"]):
        rel["last_model_actual"] = str(task["model_actual"])
        changed = True
    if marker and rel.get("last_synced_marker") != marker and t_status in ("completed", "needs_input", "needs_approval"):
        rel["turn_count"] = int(rel.get("turn_count") or 0) + 1
        rel["last_synced_marker"] = marker
        changed = True
    return changed


def _sync_relay_from_completed_task(task: dict[str, Any]) -> None:
    """Idempotently save the latest remote conversation IDs to the host relay ledger when the task settles."""
    r_key = str(task.get("relay_session_key") or "").strip()
    if not r_key:
        return
    with _relay_flock(r_key) as sk:
        rel = _read_relay_unlocked(sk)
        if _apply_task_to_relay_unlocked(rel, task):
            _write_relay_unlocked(sk, rel)


def _validate_task_id(task_id: str) -> str:
    tid = str(task_id or "").strip()
    if not TASK_ID_RE.fullmatch(tid):
        raise ValueError("Invalid task_id. Use 8 to 64 lowercase letters, digits, underscores, or hyphens.")
    return tid


def _task_json_path(task_id: str) -> Path:
    tid = _validate_task_id(task_id)
    return _tasks_dir() / f"{tid}.json"


def _task_lock_path(task_id: str) -> Path:
    tid = _validate_task_id(task_id)
    return _tasks_dir() / f"{tid}.lock"


def _task_log_path(task_id: str) -> Path:
    tid = _validate_task_id(task_id)
    return _tasks_dir() / f"{tid}.worker.log"


@contextmanager
def _task_flock(task_id: str) -> Iterator[None]:
    lp = _task_lock_path(task_id)
    fd = os.open(str(lp), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.chmod(lp, 0o600)
    except OSError:
        pass
    try:
        agx_platform.flock(fd, agx_platform.LOCK_EX)
        yield
    finally:
        try:
            agx_platform.flock(fd, agx_platform.LOCK_UN)
        finally:
            os.close(fd)


def _read_task_unlocked(task_id: str) -> dict[str, Any] | None:
    p = _task_json_path(task_id)
    if not p.is_file():
        return None
    try:
        data = json.loads(ga.read_private(p, "task:" + p.stem))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _write_task_unlocked(task_id: str, data: dict[str, Any]) -> None:
    p = _task_json_path(task_id)
    _write_ledger(p, data, "task")


def _is_expected_worker_alive(pid: int, task_id: str) -> bool:
    """Verify the PID is alive and belongs to this task's _mcp-worker, guarding against PID reuse."""
    if not isinstance(pid, int) or pid <= 1:
        return False
    if os.name == "nt":
        return agx_platform.worker_event_exists(pid, task_id)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    except OSError:
        return False
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        cmd = (proc.stdout or "").strip()
        return ("_mcp-worker" in cmd) and (task_id in cmd)
    except Exception:  # noqa: BLE001
        return False


def _reconcile_task_unlocked(task_id: str, task: dict[str, Any]) -> dict[str, Any]:
    """Mark a running task as failed if its worker has died or exited unexpectedly."""
    if task.get("status") != "running":
        return task
    pid = int(task.get("worker_pid") or 0)
    started_ts = float(task.get("round_started_ts") or 0.0)
    # Give the new worker a two-second grace period before checking whether it is alive.
    if pid > 1 and _is_expected_worker_alive(pid, task_id):
        return task
    if started_ts > 0 and (time.time() - started_ts) < 2.0:
        return task
    task["status"] = "failed"
    task["worker_pid"] = 0
    task["updated_at"] = _utc_now_iso()
    err_msg = "The background worker exited unexpectedly."
    errs = list(task.get("errors") or [])
    if err_msg not in errs:
        errs.append(err_msg)
    task["errors"] = errs
    _write_task_unlocked(task_id, task)
    return task


def _cleanup_expired_relays() -> None:
    """Remove relay session ledgers and lock files inactive for more than 30 days."""
    now = time.time()
    try:
        rd = _relays_dir()
    except OSError:
        return
    for p in rd.glob("*.json"):
        try:
            if (now - p.stat().st_mtime) < RELAY_TTL_SECONDS:
                continue
            sk = p.stem
            if not _SAFE_SESSION_KEY_RE.fullmatch(sk):
                continue
            with _relay_flock(sk):
                if p.exists() and (now - p.stat().st_mtime) >= RELAY_TTL_SECONDS:
                    p.unlink(missing_ok=True)
                    _relay_lock_path(sk).unlink(missing_ok=True)
        except OSError:
            continue


def _cleanup_expired_tasks() -> None:
    """Remove finished task ledgers older than seven days and relay ledgers inactive for more than 30 days."""
    _cleanup_expired_relays()
    now = time.time()
    try:
        d = _tasks_dir()
    except OSError:
        return
    for p in d.glob("*.json"):
        try:
            st = p.stat()
            if (now - st.st_mtime) < TASK_TTL_SECONDS:
                continue
            tid = p.stem
            if not TASK_ID_RE.fullmatch(tid):
                continue
            with _task_flock(tid):
                data = _read_task_unlocked(tid)
                if data and data.get("status") == "running":
                    if _is_expected_worker_alive(int(data.get("worker_pid") or 0), tid):
                        continue
                for target in (_task_json_path(tid), _task_log_path(tid), _task_lock_path(tid)):
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass
        except OSError:
            continue


def _spawn_detached_worker(task_id: str, worker_token: str) -> int:
    """Start a detached worker with start_new_session=True so it survives the parent stdio process."""
    script_path = ga.get_self_entrypoint_path()
    env = dict(os.environ)
    env["AGX_HOME"] = str(ga.BASE_DIR)
    # Only the task ledger should carry diagnostics. Libraries may print raw responses.
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", "-X", "utf8", str(script_path), "_mcp-worker", task_id],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=os.name != "nt",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        close_fds=True,
        env=env,
    )
    # Reap the child while the MCP host is alive, without delaying its shutdown.
    threading.Thread(target=proc.wait, daemon=True).start()
    # Keep the worker nonce off the process command line and out of the environment.
    assert proc.stdin is not None
    try:
        proc.stdin.write(worker_token.encode("ascii") + b"\n")
    finally:
        proc.stdin.close()
    return int(proc.pid)


def _derive_terminal_status(ok: bool, prompts: list[dict[str, Any]], cancelled: bool) -> str:
    if cancelled:
        return "cancelled"
    if not ok:
        return "failed"
    if any(p.get("kind") == "action_card" for p in prompts):
        return "needs_approval"
    if any(p.get("kind") == "questionnaire" for p in prompts):
        return "needs_input"
    return "completed"


def run_detached_worker(task_id: str, worker_token: str) -> int:
    """Background worker entry point for `agx _mcp-worker <task_id>`."""
    tid = _validate_task_id(task_id)
    cancel_event = agx_platform.WorkerEvent(tid) if os.name == "nt" else _make_sigterm_cancel_event()

    with _task_flock(tid):
        task = _read_task_unlocked(tid)
        if not task or task.get("worker_token") != worker_token:
            return 0
        req_cfg = dict(task.get("pending_request") or {})
        conv_id = str(task.get("conversation_id") or "")
        parent_req_id = str(task.get("parent_request_id") or "")
        parent_resp_id = str(task.get("parent_response_id") or "")
        task["worker_pid"] = os.getpid()
        task["updated_at"] = _utc_now_iso()
        _write_task_unlocked(tid, task)

    prompt_text = str(req_cfg.get("prompt") or "")
    if not prompt_text:
        with _task_flock(tid):
            t = _read_task_unlocked(tid)
            if t and t.get("worker_token") == worker_token:
                t["status"] = "failed"
                t["errors"] = ["Task prompt is empty."]
                t["worker_pid"] = 0
                t["updated_at"] = _utc_now_iso()
                _write_task_unlocked(tid, t)
        return 1

    last_flush_ts = 0.0
    live_thoughts: list[str] = []
    live_statuses: list[str] = []
    live_text = ""

    def _on_frame(snap: dict[str, Any], _raw: dict[str, Any]) -> None:
        nonlocal last_flush_ts, live_text
        changed = False
        for th in snap.get("thoughts") or []:
            s = str(th).strip()
            if s and s not in live_thoughts:
                live_thoughts.append(s)
                changed = True
        for st in snap.get("status_updates") or []:
            s = str(st).strip()
            if s and s not in live_statuses:
                live_statuses.append(s)
                changed = True
        if snap.get("text"):
            nt = str(snap["text"])
            if len(nt) >= len(live_text):
                live_text = nt
                changed = True
        now = time.monotonic()
        if changed and (now - last_flush_ts >= 1.0):
            last_flush_ts = now
            with _task_flock(tid):
                cur = _read_task_unlocked(tid)
                if cur and cur.get("worker_token") == worker_token and cur.get("status") == "running":
                    cur["live_thoughts"] = live_thoughts[-12:]
                    cur["live_statuses"] = live_statuses[-12:]
                    cur["live_text_preview"] = live_text[-1200:]
                    if snap.get("conversationId"):
                        cur["conversation_id"] = str(snap["conversationId"])
                    cur["updated_at"] = _utc_now_iso()
                    _write_task_unlocked(tid, cur)

    try:
        state, cookie_str = _load_auth_or_auto_refresh(sync_if_missing=True)
        if not state.get("logged_in"):
            raise RuntimeError("Sign in to Gemini Agent by running `agx login` in your terminal to connect Chrome or import cookies.")

        # Resolve the target conversation or link if the parent IDs are still missing.
        raw_conv_target = str(req_cfg.get("conversation_target") or "").strip()
        if raw_conv_target and not conv_id:
            resolved = isup.resolve_conversation_target(raw_conv_target, state, cookie_str, load_turns=True, history_limit=4)
            conv_id = str(resolved["conversation_id"])
            parent_req_id = str(resolved.get("parent_request_id") or "")
            parent_resp_id = str(resolved.get("parent_response_id") or "")
            with _task_flock(tid):
                cur = _read_task_unlocked(tid)
                if cur and cur.get("worker_token") == worker_token:
                    cur["conversation_id"] = conv_id
                    cur["parent_request_id"] = parent_req_id
                    cur["parent_response_id"] = parent_resp_id
                    cur["updated_at"] = _utc_now_iso()
                    _write_task_unlocked(tid, cur)

        result = ga.stream_gemini_turn(
            prompt_text,
            state,
            cookie_str,
            model=req_cfg.get("model") or None,
            effort=req_cfg.get("effort") or None,
            transport=req_cfg.get("transport") or None,
            feature_mode=req_cfg.get("feature_mode") or None,
            conversation_id=conv_id,
            parent_request_id=parent_req_id,
            parent_response_id=parent_resp_id,
            timeout=int(req_cfg.get("timeout") or ga._get_effective_stream_timeout()),
            allow_unauth=False,
            persist_conversation=False,
            on_frame=_on_frame,
            cancel_event=cancel_event,
        )
        summary = result.get("summary") or {}
        prompts = list(summary.get("interactive_prompts") or [])
        cancelled = bool(result.get("cancelled") or cancel_event.is_set())
        ok = bool(result.get("ok")) and not cancelled
        final_status = _derive_terminal_status(ok, prompts, cancelled)

        err_list: list[str] = []
        for e in summary.get("errors") or []:
            if isinstance(e, dict):
                cs = ga.format_error_code(e)
                msg = str(e.get("message") or "Remote request failed.")
                hint = ga.error_hint_for_code(cs)
                err_list.append(_redact_diagnostic(f"code={cs} {msg}{hint}", worker_token))
            else:
                err_list.append(_redact_diagnostic(str(e), worker_token))
        if result.get("timed_out"):
            err_list.append(f"The stream timed out after {int(req_cfg.get('timeout') or ga._get_effective_stream_timeout())} seconds.")
        if not ok and not cancelled and not err_list:
            err_list.append("The stream failed without a structured error. Check your connection and sign-in.")

        raw_ans = str(summary.get("text") or "")
        disp_ans = str(summary.get("display_text") if summary.get("display_text") is not None else raw_ans)
        code_blocks = ga.extract_code_blocks(raw_ans)

        with _task_flock(tid):
            cur = _read_task_unlocked(tid)
            if not cur or cur.get("worker_token") != worker_token:
                return 0
            if summary.get("conversationId"):
                cur["conversation_id"] = str(summary["conversationId"])
            if summary.get("requestId"):
                cur["parent_request_id"] = str(summary["requestId"])
            if summary.get("responseId"):
                cur["parent_response_id"] = str(summary["responseId"])
            cur["status"] = final_status
            cur["worker_pid"] = 0
            cur["model_actual"] = str(summary.get("modelAttributionName") or (result.get("meta") or {}).get("model_display") or "")
            cur["elapsed"] = round(float(result.get("elapsed") or 0.0), 2)
            cur["telemetry"] = result.get("telemetry") or summary.get("telemetry") or {}
            cur["text"] = raw_ans
            cur["display_text"] = disp_ans
            cur["thoughts"] = list(summary.get("thoughts") or live_thoughts)
            cur["status_updates"] = list(summary.get("status_updates") or live_statuses)
            cur["code_blocks"] = code_blocks
            cur["interactive_prompts"] = prompts
            cur["errors"] = err_list
            cur["updated_at"] = _utc_now_iso()
            rounds = list(cur.get("rounds") or [])
            rounds.append({
                "round": len(rounds) + 1,
                "prompt_preview": prompt_text[:200],
                "status": final_status,
                "elapsed": cur["elapsed"],
                "request_id": cur.get("parent_request_id") or "",
                "response_id": cur.get("parent_response_id") or "",
                "completed_at": cur["updated_at"],
            })
            cur["rounds"] = rounds[-20:]
            _write_task_unlocked(tid, cur)
        _sync_relay_from_completed_task(cur)
        return 0 if ok else 1
    except Exception as exc:  # noqa: BLE001
        err_detail = _redact_diagnostic(f"{type(exc).__name__}: {exc}", worker_token)
        with _task_flock(tid):
            cur = _read_task_unlocked(tid)
            if cur and cur.get("worker_token") == worker_token:
                cur["status"] = "cancelled" if cancel_event.is_set() else "failed"
                cur["worker_pid"] = 0
                cur["errors"] = [err_detail]
                cur["updated_at"] = _utc_now_iso()
                _write_task_unlocked(tid, cur)
        return 1


def _make_sigterm_cancel_event() -> Any:
    ev = threading.Event()

    def _handle(_signum: int, _frame: Any) -> None:
        ev.set()

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)
    return ev


def _wait_task_briefly(task_id: str, wait_seconds: float) -> dict[str, Any]:
    """Wait briefly for a task to settle within the allowed time limit."""
    cap = max(0.0, min(float(wait_seconds or 0.0), MAX_WAIT_SECONDS))
    deadline = time.monotonic() + cap
    while True:
        with _task_flock(task_id):
            t = _read_task_unlocked(task_id)
            if t is None:
                raise ValueError(f"Task not found: {task_id}")
            t = _reconcile_task_unlocked(task_id, t)
        if t.get("status") != "running":
            _sync_relay_from_completed_task(t)
            return t
        if time.monotonic() >= deadline:
            return t
        time.sleep(min(0.4, max(0.05, deadline - time.monotonic())))


def _filter_task_fields(value: Any, worker_token: str) -> Any:
    """Exclude internal fields in nested payloads without rewriting user commands."""
    if isinstance(value, dict):
        return {
            key: _filter_task_fields(item, worker_token)
            for key, item in value.items()
            if key not in ("worker_token", "raw_preview", "stderr_text")
            and not (worker_token and worker_token in str(key))
        }
    if isinstance(value, list):
        return [_filter_task_fields(item, worker_token) for item in value]
    if isinstance(value, str) and worker_token:
        return value.replace(worker_token, "[REDACTED_CREDENTIAL]")
    return value


def _public_task_view(task: dict[str, Any], *, max_text_chars: int = 16000) -> dict[str, Any]:
    """Build a structured task view for the MCP caller, omitting internal tokens and limiting response length."""
    status = str(task.get("status") or "unknown")
    disp = str(task.get("display_text") or task.get("text") or "")
    truncated = False
    if max_text_chars > 0 and len(disp) > max_text_chars:
        disp = disp[:max_text_chars] + f"\n... (Truncated from {len(disp)} characters. Use agx_conversation_read or increase max_text_chars.)"
        truncated = True
    view: dict[str, Any] = {
        "task_id": task.get("task_id"),
        "status": status,
        "conversation_id": task.get("conversation_id") or "",
        "parent_request_id": task.get("parent_request_id") or "",
        "parent_response_id": task.get("parent_response_id") or "",
        "model": task.get("model_actual") or (task.get("pending_request") or {}).get("model") or "",
        "elapsed": task.get("elapsed", 0.0),
        "telemetry": task.get("telemetry") or {},
        "round_count": len(task.get("rounds") or []),
        "updated_at": task.get("updated_at") or "",
    }
    if status == "running":
        view["live_thoughts"] = list(task.get("live_thoughts") or [])[-6:]
        view["live_statuses"] = list(task.get("live_statuses") or [])[-6:]
        view["live_text_preview"] = str(task.get("live_text_preview") or "")[-600:]
        view["next_action"] = "The task is still running remotely. Poll again with agx_task_status."
    else:
        view["display_text"] = disp
        view["text_truncated"] = truncated
        view["thoughts"] = list(task.get("thoughts") or [])[-12:]
        view["status_updates"] = list(task.get("status_updates") or [])[-12:]
        view["code_blocks"] = list(task.get("code_blocks") or [])
        view["interactive_prompts"] = list(task.get("interactive_prompts") or [])
        # Previously written ledgers can still contain unsanitized errors.
        view["errors"] = [
            _redact_diagnostic(str(error), str(task.get("worker_token") or ""))
            for error in task.get("errors") or []
        ]
        if status == "needs_approval":
            view["next_action"] = (
                "The remote sandbox displayed a type-154 action confirmation card. Show the user the full warning and exact command from interactive_prompts. "
                "After the user explicitly confirms their choice, call agx_task_reply(task_id=..., action_choice=..., user_confirmed=true)."
            )
        elif status == "needs_input":
            view["next_action"] = (
                "The server displayed a type-151 questionnaire. Call agx_task_reply(task_id=..., questionnaire_answers=[...]) to submit the answers and continue."
            )
    return _filter_task_fields(view, str(task.get("worker_token") or ""))


# ---------------------------------------------------------------------------
# MCP tool handlers
# ---------------------------------------------------------------------------

def _tool_auth_status(args: dict[str, Any]) -> dict[str, Any]:
    verify = bool(args.get("verify", False))
    state = ga.load_state()
    cookie_str = ga.load_cookie()
    sync_error = ""
    if cookie_str and (verify or not state.get("synced_at")):
        try:
            state = ga.perform_sync(allow_unauth=False, quiet=True)
        except Exception as exc:  # noqa: BLE001
            sync_error = _redact_diagnostic(str(exc))
    if not state.get("logged_in"):
        try:
            import chrome_cookie as _cc

            ok_ref, new_ck, new_st = _cc.try_auto_refresh_from_chrome(state)
            if ok_ref and new_ck:
                cookie_str, state = new_ck, new_st
                sync_error = ""
        except Exception:  # noqa: BLE001
            pass
    cookies = ga.cookie_to_dict(cookie_str)
    health = ga.check_cookie_health(cookies)
    defaults = ga.get_effective_defaults(state)
    models = [
        {
            "display": ga.model_display_name_from_record(m),
            "aliases": ga.model_short_aliases(m),
            "mode_id": m.get("id", ""),
            "category": m.get("mode_category", ""),
        }
        for m in (state.get("available_models") or [])
        if isinstance(m, dict)
    ]
    return {
        "logged_in": bool(state.get("logged_in")),
        "synced_at": state.get("synced_at") or "",
        "account_masked": ga.mask_secret(str(state.get("email") or ""), False),
        "authuser": state.get("authuser", "0"),
        "cookie_keys": health.get("total_keys", 0),
        "cookie_core_ok": bool(health.get("core_ok")),
        "webchannel_signing_ok": bool(health.get("signing_ok")),
        "defaults": defaults,
        "available_models": models,
        "sync_error": sync_error,
        "remediation": "" if state.get("logged_in") else "Run `agx login` in your terminal to import and sync current browser cookies.",
    }


def _load_auth_or_auto_refresh(*, sync_if_missing: bool = False) -> tuple[dict[str, Any], str]:
    """Load the session and cookies. If marked signed out and linked to local Chrome, try one background refresh."""
    state = ga.load_state()
    cookie_str = ga.load_cookie()
    if sync_if_missing and cookie_str and not state.get("synced_at"):
        state = ga.perform_sync(allow_unauth=False, quiet=True)
    if not state.get("logged_in"):
        try:
            import chrome_cookie as _cc

            ok_ref, new_ck, new_st = _cc.try_auto_refresh_from_chrome(state)
            if ok_ref and new_ck:
                return new_st, new_ck
        except Exception:  # noqa: BLE001
            pass
    return state, cookie_str


def _tool_conversations_list(args: dict[str, Any]) -> dict[str, Any]:
    state, cookie_str = _load_auth_or_auto_refresh()
    if not state.get("logged_in"):
        raise RuntimeError("Sign-in is required or the cookies have expired. Run `agx login` in your terminal to connect Chrome.")
    limit = max(1, min(int(args.get("limit", 25) or 25), 50))
    include_all = bool(args.get("include_all", True))
    page_token = str(args.get("page_token") or "").strip() or None
    query = str(args.get("query") or "").strip().lower()

    res = isup.fetch_account_conversations(
        state,
        cookie_str,
        limit=limit,
        include_all=include_all,
        page_token=page_token,
    )
    if res.get("auth_expired") and not res.get("conversations"):
        raise RuntimeError("The sign-in cookies have expired. Run `agx login` in the host terminal to connect Chrome.")
    convs = list(res.get("conversations") or [])
    if query:
        convs = [c for c in convs if query in str(c.get("title") or "").lower() or query in str(c.get("id") or "").lower()]
    return {
        "http_status": res.get("http_status", ""),
        "count": len(convs),
        "conversations": convs,
        "next_page_token": res.get("next_page_token") or "",
        "refreshed_from_chrome": bool(res.get("refreshed_from_chrome")),
    }


def _tool_conversation_read(args: dict[str, Any]) -> dict[str, Any]:
    target = str(args.get("conversation") or "").strip()
    if not target:
        raise ValueError("Missing required parameter `conversation`. Provide a c_xxx ID, a Gemini Web URL, or a share.gemini.google link.")
    state, cookie_str = _load_auth_or_auto_refresh()
    if not state.get("logged_in"):
        raise RuntimeError("Sign-in is required or the cookies have expired. Run `agx login` in your terminal to connect Chrome.")
    limit = max(1, min(int(args.get("limit", 8) or 8), 20))
    max_chars = max(200, min(int(args.get("max_chars_per_turn", 4000) or 4000), 30000))
    include_thoughts = bool(args.get("include_thoughts", False))

    resolved = isup.resolve_conversation_target(target, state, cookie_str, load_turns=True, history_limit=limit)
    out_turns: list[dict[str, Any]] = []
    for idx, t in enumerate(resolved.get("turns") or [], 1):
        u_txt = str(t.get("user_text") or "")
        a_txt = str(t.get("display_text") or "")
        item: dict[str, Any] = {
            "turn_index": idx,
            "request_id": t.get("requestId") or "",
            "response_id": t.get("responseId") or "",
            "user_text": u_txt[:max_chars],
            "assistant_text": a_txt[:max_chars],
            "assistant_truncated": len(a_txt) > max_chars,
            "code_blocks": ga.extract_code_blocks(str(t.get("assistant_text") or "")),
            "interactive_prompts": list(t.get("interactive_prompts") or []),
        }
        if include_thoughts:
            item["thoughts"] = list(t.get("thoughts") or [])
        out_turns.append(item)
    return {
        "conversation_id": resolved["conversation_id"],
        "title": resolved.get("title") or "",
        "source": resolved.get("source") or "",
        "parent_request_id": resolved.get("parent_request_id") or "",
        "parent_response_id": resolved.get("parent_response_id") or "",
        "turns_count": len(out_turns),
        "turns": out_turns,
    }


def _tool_task_start(args: dict[str, Any]) -> dict[str, Any]:
    _cleanup_expired_tasks()
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("Missing required parameter `prompt`.")

    # Validate the model, effort, transport, and feature mode before creating the task.
    state, _ = _load_auth_or_auto_refresh()
    if not state.get("logged_in"):
        raise RuntimeError("Sign-in is required or the cookies have expired. Run `agx login` in your terminal to connect Chrome.")

    model_arg = str(args.get("model") or "").strip() or None
    effort_arg = str(args.get("effort") or "").strip() or None
    transport_arg = str(args.get("transport") or "").strip().lower() or None
    feature_arg = _validate_mcp_feature_arg(args.get("feature_mode"), state)
    if model_arg is not None:
        ga.resolve_model_spec(model_arg, "", state)
    if effort_arg is not None:
        ga.resolve_effort_spec(effort_arg)
    if transport_arg is not None and transport_arg not in ("http", "webchannel"):
        raise ValueError("`transport` must be 'http' or 'webchannel'.")

    def_to = ga._get_effective_stream_timeout()
    timeout_s = max(MIN_TIMEOUT_SECONDS, min(int(args.get("timeout", def_to) or def_to), MAX_TIMEOUT_SECONDS))
    wait_s = max(0.0, min(float(args.get("wait_seconds", 0.0) or 0.0), MAX_WAIT_SECONDS))
    conv_target = str(args.get("conversation") or "").strip()

    task_id = f"gt_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    worker_token = uuid.uuid4().hex
    now_iso = _utc_now_iso()

    task_doc: dict[str, Any] = {
        "task_id": task_id,
        "status": "running",
        "created_at": now_iso,
        "updated_at": now_iso,
        "round_started_ts": time.time(),
        "worker_pid": 0,
        "worker_token": worker_token,
        "conversation_id": conv_target if isup.CONV_ID_RE.match(conv_target) else "",
        "parent_request_id": str(args.get("parent_request_id") or "").strip(),
        "parent_response_id": str(args.get("parent_response_id") or "").strip(),
        "pending_request": {
            "prompt": prompt,
            "conversation_target": conv_target,
            "model": model_arg,
            "effort": effort_arg,
            "transport": transport_arg,
            "feature_mode": feature_arg,
            "timeout": timeout_s,
        },
        "rounds": [],
        "live_thoughts": [],
        "live_statuses": [],
        "live_text_preview": "",
        "errors": [],
    }

    with _task_flock(task_id):
        _write_task_unlocked(task_id, task_doc)
        pid = _spawn_detached_worker(task_id, worker_token)
        task_doc["worker_pid"] = pid
        _write_task_unlocked(task_id, task_doc)

    if wait_s > 0:
        task_doc = _wait_task_briefly(task_id, wait_s)
    return _public_task_view(task_doc)


def _tool_task_status(args: dict[str, Any]) -> dict[str, Any]:
    raw_tid = str(args.get("task_id") or "").strip()
    if not raw_tid:
        # List summaries of recent local MCP tasks.
        items: list[dict[str, Any]] = []
        for p in sorted(_tasks_dir().glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:20]:
            tid = p.stem
            if not TASK_ID_RE.fullmatch(tid):
                continue
            with _task_flock(tid):
                t = _read_task_unlocked(tid)
                if t is None:
                    continue
                t = _reconcile_task_unlocked(tid, t)
                items.append({
                    "task_id": tid,
                    "status": t.get("status"),
                    "conversation_id": t.get("conversation_id") or "",
                    "rounds": len(t.get("rounds") or []),
                    "updated_at": t.get("updated_at") or "",
                })
        return {"count": len(items), "tasks": items}

    tid = _validate_task_id(raw_tid)
    wait_s = max(0.0, min(float(args.get("wait_seconds", 0.0) or 0.0), MAX_WAIT_SECONDS))
    max_chars = max(500, min(int(args.get("max_text_chars", 16000) or 16000), 60000))
    task = _wait_task_briefly(tid, wait_s)
    return _public_task_view(task, max_text_chars=max_chars)


def _tool_task_reply(args: dict[str, Any]) -> dict[str, Any]:
    tid = _validate_task_id(str(args.get("task_id") or ""))
    wait_s = max(0.0, min(float(args.get("wait_seconds", 0.0) or 0.0), MAX_WAIT_SECONDS))

    with _task_flock(tid):
        task = _read_task_unlocked(tid)
        if task is None:
            raise ValueError(f"Task not found: {tid}")
        task = _reconcile_task_unlocked(tid, task)
        cur_status = str(task.get("status") or "")
        if cur_status == "running":
            raise RuntimeError(f"Task {tid} is still running. Wait for it to finish or call agx_task_cancel first.")

        prompts = list(task.get("interactive_prompts") or [])
        reply_text = ""

        # Enforce the approval gate for type-154 action confirmation cards.
        if cur_status == "needs_approval":
            action_card = next((p for p in prompts if p.get("kind") == "action_card"), None)
            if args.get("user_confirmed") is not True:
                raise PermissionError(
                    "Approval is required. The task is in `needs_approval` for a type-154 action confirmation card. "
                    "Show the user the full risk warning and exact command. After explicit confirmation, submit `user_confirmed: true` and `action_choice`."
                )
            choice = str(args.get("action_choice") or args.get("prompt") or "").strip()
            if not choice:
                raise ValueError("Provide `action_choice` using the exact button value or label from the card.")
            if action_card:
                valid_vals = {
                    str(o.get("value") or "").strip()
                    for o in (action_card.get("options") or [])
                } | {
                    str(o.get("label") or "").strip()
                    for o in (action_card.get("options") or [])
                }
                if valid_vals and choice not in valid_vals:
                    raise ValueError(f"`action_choice` must match one of the card's buttons: {sorted(valid_vals)}")
            reply_text = choice

        # Submit structured answers to a type-151 questionnaire.
        elif args.get("questionnaire_answers") is not None:
            q_answers = args.get("questionnaire_answers")
            if not isinstance(q_answers, list) or not q_answers:
                raise ValueError("`questionnaire_answers` must be a non-empty array of strings.")
            q_card = next((p for p in prompts if p.get("kind") == "questionnaire"), None)
            if not q_card:
                raise ValueError("The latest task turn has no type-151 questionnaire to answer.")
            qs = q_card.get("questions") or []
            if len(q_answers) != len(qs):
                raise ValueError(f"Expected {len(qs)} answers, received {len(q_answers)}.")
            st_loc, _ = _load_auth_or_auto_refresh()
            reply_text = isup.format_questionnaire_answer(
                qs,
                [str(x) for x in q_answers],
                locale=ga._get_effective_locale(st_loc),
            )

        # Select a suggested follow-up by its index.
        elif args.get("elicitation_index") is not None:
            idx = int(args["elicitation_index"])
            el_card = next((p for p in prompts if p.get("kind") == "elicitations"), None)
            if not el_card:
                raise ValueError("The latest task turn has no suggested follow-ups.")
            opts = el_card.get("options") or []
            if not (1 <= idx <= len(opts)):
                raise ValueError(f"`elicitation_index` is out of range. Choose from 1 to {len(opts)}.")
            reply_text = str(opts[idx - 1]["value"])

        # Continue the conversation with a follow-up prompt.
        else:
            reply_text = str(args.get("prompt") or "").strip()

        if not reply_text:
            raise ValueError("Missing reply. Provide `prompt`, `questionnaire_answers`, `action_choice`, or `elicitation_index`.")

        prev_req = dict(task.get("pending_request") or {})
        def_rep_to = ga._get_effective_stream_timeout()
        timeout_s = max(
            MIN_TIMEOUT_SECONDS,
            min(int(args.get("timeout") or prev_req.get("timeout") or def_rep_to), MAX_TIMEOUT_SECONDS),
        )
        worker_token = uuid.uuid4().hex
        task["status"] = "running"
        task["round_started_ts"] = time.time()
        task["worker_token"] = worker_token
        task["updated_at"] = _utc_now_iso()
        task["live_thoughts"] = []
        task["live_statuses"] = []
        task["live_text_preview"] = ""
        task["errors"] = []
        st_rep, _ = _load_auth_or_auto_refresh()
        rep_fm = _validate_mcp_feature_arg(args.get("feature_mode") or prev_req.get("feature_mode"), st_rep)
        task["pending_request"] = {
            "prompt": reply_text,
            "conversation_target": str(task.get("conversation_id") or ""),
            "model": str(args.get("model") or prev_req.get("model") or "").strip() or None,
            "effort": str(args.get("effort") or prev_req.get("effort") or "").strip() or None,
            "transport": str(args.get("transport") or prev_req.get("transport") or "").strip() or None,
            "feature_mode": rep_fm,
            "timeout": timeout_s,
        }
        _write_task_unlocked(tid, task)
        pid = _spawn_detached_worker(tid, worker_token)
        task["worker_pid"] = pid
        _write_task_unlocked(tid, task)

    if wait_s > 0:
        task = _wait_task_briefly(tid, wait_s)
    return _public_task_view(task)


def _parse_mcp_model_and_effort(
    raw_model: str | None,
    raw_effort: str | None,
    state: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Parse the model and effort, including combined forms such as `carbon-max` and `gemini-4-neon-xhigh`."""
    m_val = str(raw_model or "").strip() or None
    e_val = str(raw_effort or "").strip().lower() or None
    if m_val is not None:
        try:
            import model_bridge as mb

            cleaned = mb.strip_provider_prefix(m_val)
            low = re.sub(r"[\s_]+", "-", cleaned.lower()).strip("-")
            low_no_gem = low.removeprefix("gemini-") if low.startswith("gemini-") else low
            for suffix, eff in mb.EFFORT_SUFFIX_RULES:
                if low_no_gem.endswith(suffix) and len(low_no_gem) > len(suffix):
                    cand_base = low_no_gem[: len(low_no_gem) - len(suffix)]
                    try:
                        ga.resolve_model_spec(cand_base, "", state)
                        m_val = cand_base
                        if e_val is None:
                            e_val = eff
                        break
                    except ValueError:
                        continue
            else:
                try:
                    ga.resolve_model_spec(m_val, "", state)
                except ValueError:
                    ga.resolve_model_spec(low_no_gem, "", state)
                    m_val = low_no_gem
        except ImportError:
            ga.resolve_model_spec(m_val, "", state)

    if e_val is not None:
        eff_aliases = {"xhigh": "max", "deep-think": "max", "deep": "max", "extended": "high", "standard": "low", "minimal": "low"}
        e_val = eff_aliases.get(e_val, e_val)
        ga.resolve_effort_spec(e_val)
    return m_val, e_val


def _build_mcp_selectable_catalog(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Build the model catalog from the account's available_models, with presets as an offline fallback."""
    avail = state.get("available_models")
    if isinstance(avail, list) and avail:
        catalog: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        eff_by_cat = {
            "MODE_CATEGORY_ULTRA": "max",
            "MODE_CATEGORY_PRO": "max",
            "MODE_CATEGORY_THINKING": "high",
            "MODE_CATEGORY_FAST_DYNAMIC_THINKING": "high",
            "MODE_CATEGORY_FAST": "auto",
            "MODE_CATEGORY_FLASH_PLUS": "auto",
            "MODE_CATEGORY_FLASH_LITE": "auto",
            "MODE_CATEGORY_AUTO": "auto",
        }
        cat_rank = {
            "MODE_CATEGORY_ULTRA": 0,
            "MODE_CATEGORY_PRO": 1,
            "MODE_CATEGORY_THINKING": 2,
            "MODE_CATEGORY_FAST_DYNAMIC_THINKING": 3,
            "MODE_CATEGORY_FLASH_PLUS": 4,
            "MODE_CATEGORY_FAST": 5,
            "MODE_CATEGORY_FLASH_LITE": 6,
            "MODE_CATEGORY_AUTO": 7,
        }
        sorted_avail = sorted(
            (r for r in avail if isinstance(r, dict)),
            key=lambda r: cat_rank.get(str(r.get("mode_category") or "").strip(), 6),
        )
        for rec in sorted_avail:
            disp = ga.model_display_name_from_record(rec)
            aliases = ga.model_short_aliases(rec)
            cat = str(rec.get("mode_category") or "")
            mid = str(rec.get("id") or "")
            primary_id = aliases[0] if aliases else (mid or disp.lower())
            if not primary_id or primary_id in seen_ids:
                continue
            seen_ids.add(primary_id)
            rec_eff = eff_by_cat.get(cat, "auto")
            sel_alias = f"{primary_id}-max" if cat == "MODE_CATEGORY_ULTRA" else (f"{primary_id}-xhigh" if cat == "MODE_CATEGORY_PRO" else primary_id)
            catalog.append({
                "id": primary_id,
                "selector_alias": sel_alias,
                "display": disp,
                "recommended_effort": rec_eff,
                "category": cat,
                "mode_id": mid,
            })
        if "auto" not in seen_ids:
            catalog.append({
                "id": "auto",
                "selector_alias": "auto",
                "display": "Auto (Gemini Web Dynamic)",
                "recommended_effort": "auto",
                "category": "MODE_CATEGORY_AUTO",
            })
        return catalog

    return [
        {"id": "auto", "selector_alias": "auto", "display": "Auto (Gemini Web Dynamic)", "recommended_effort": "auto", "category": "MODE_CATEGORY_AUTO"},
        {"id": "carbon", "selector_alias": "carbon-max", "display": "4 Carbon (Ultra / Deep Think)", "recommended_effort": "max", "category": "MODE_CATEGORY_ULTRA"},
        {"id": "neon", "selector_alias": "neon-xhigh", "display": "4 Neon (Pro / Extra High)", "recommended_effort": "max", "category": "MODE_CATEGORY_PRO"},
        {"id": "hydrogen", "selector_alias": "hydrogen", "display": "4 Hydrogen (Fast)", "recommended_effort": "auto", "category": "MODE_CATEGORY_FAST"},
    ]


def _validate_mcp_feature_arg(raw_val: Any, state: dict[str, Any]) -> str | None:
    s = str(raw_val or "").strip().lower()
    if not s:
        return None
    if s == "auto":
        return ga._normalize_feature_mode_key("auto", state)
    norm = ga._normalize_feature_mode_key(s, state)
    if norm not in ga.FEATURE_MODE_MAP:
        raise ValueError(f"`feature_mode` must be one of: auto, {', '.join(ga.FEATURE_MODE_MAP.keys())}.")
    return norm


def _tool_mcp_model(args: dict[str, Any]) -> dict[str, Any]:
    """List models and update model, effort, or context relay settings."""
    state, cookie_str = _load_auth_or_auto_refresh()
    raw_sk = str(args.get("session_key") or "default").strip()
    m_val, e_val = _parse_mcp_model_and_effort(args.get("model"), args.get("effort"), state)
    f_val = _validate_mcp_feature_arg(args.get("feature_mode"), state)
    sub_id_arg = str(args.get("subagent_id") or "").strip() if args.get("subagent_id") is not None else None

    bind_conv = str(args.get("bind_conversation") or "").strip()
    resolved_bind: dict[str, Any] | None = None
    if bind_conv:
        if not state.get("logged_in"):
            raise RuntimeError("Sign in to Gemini Agent by running `agx login` in your terminal.")
        resolved_bind = isup.resolve_conversation_target(bind_conv, state, cookie_str, load_turns=True, history_limit=2)

    if bool(args.get("update_global", False)) and (m_val or e_val or f_val):
        touched_keys: set[str] = set()
        with ga._state_flock():
            st_mut = ga.load_state() or state
            saved = dict(st_mut.get("defaults") or {}) if isinstance(st_mut.get("defaults"), dict) else {}
            if m_val:
                is_exact_hex = bool(re.fullmatch(r"[0-9a-fA-F]{16}", m_val))
                id_val = m_val if is_exact_hex else ""
                ga.resolve_model_spec(m_val, id_val, st_mut)
                saved["model"] = m_val
                saved["mode_id"] = id_val
                touched_keys.update(("model", "mode_id"))
            if e_val:
                ga.resolve_effort_spec(e_val)
                saved["effort"] = e_val
                touched_keys.add("effort")
            if f_val:
                saved["feature_mode"] = f_val
                touched_keys.add("feature_mode")
            st_mut["defaults"] = saved
            ga.save_state(st_mut)
            ga.save_env_file(st_mut)
            state = st_mut
        if touched_keys:
            try:
                import user_config as _uc

                _uc.clear_disk_defaults_keys(touched_keys)
            except Exception:  # noqa: BLE001
                pass

    defaults = ga.get_effective_defaults(state)
    with _relay_flock(raw_sk) as sk:
        rel = _read_relay_unlocked(sk)
        changed = False
        if args.get("relay_enabled") is not None:
            rel["relay_enabled"] = bool(args["relay_enabled"])
            changed = True
        if m_val is not None:
            rel["model"] = m_val
            changed = True
        if e_val is not None:
            rel["effort"] = e_val
            changed = True
        if f_val is not None:
            rel["feature_mode"] = f_val
            changed = True
        if sub_id_arg is not None and re.fullmatch(r"[A-Za-z0-9_-]{0,80}", sub_id_arg):
            rel["subagent_id"] = sub_id_arg
            changed = True
        if rel.get("relay_enabled"):
            if not rel.get("model"):
                rel["model"] = str(defaults.get("model") or "auto")
                changed = True
            if not rel.get("effort"):
                rel["effort"] = str(defaults.get("effort") or "auto")
                changed = True
        if bool(args.get("reset_context", False)):
            rel["conversation_id"] = ""
            rel["parent_request_id"] = ""
            rel["parent_response_id"] = ""
            rel["last_task_id"] = ""
            rel["last_synced_marker"] = ""
            rel["turn_count"] = 0
            rel["context_generation"] = uuid.uuid4().hex[:12]
            changed = True
        if resolved_bind is not None:
            rel["conversation_id"] = str(resolved_bind["conversation_id"])
            rel["parent_request_id"] = str(resolved_bind.get("parent_request_id") or "")
            rel["parent_response_id"] = str(resolved_bind.get("parent_response_id") or "")
            rel["last_task_id"] = ""
            rel["last_synced_marker"] = ""
            rel["turn_count"] = 0
            rel["context_generation"] = uuid.uuid4().hex[:12]
            changed = True
        if changed:
            try:
                cat_d, _, mid_d = ga.resolve_model_spec(str(rel.get("model") or defaults.get("model") or "auto"), "", state)
                rel["model_display"] = ga.format_model_display(cat_d, mid_d, state)
            except ValueError:
                rel["model_display"] = str(rel.get("model") or "auto")
            _write_relay_unlocked(sk, rel)

    eff_model = str(rel.get("model") or defaults.get("model") or "auto")
    eff_effort = str(rel.get("effort") or defaults.get("effort") or "auto")
    eff_feature = str(rel.get("feature_mode") or defaults.get("feature_mode") or "remy")
    try:
        cat_e, _, mid_e = ga.resolve_model_spec(eff_model, "", state)
        eff_display = ga.format_model_display(cat_e, mid_e, state)
    except ValueError:
        eff_display = eff_model

    return {
        "logged_in": bool(state.get("logged_in")),
        "session_key": rel["session_key"],
        "relay_enabled": bool(rel.get("relay_enabled")),
        "active_model": eff_model,
        "active_model_display": eff_display,
        "active_effort": eff_effort,
        "active_feature_mode": eff_feature,
        "conversation_id": rel.get("conversation_id") or "",
        "subagent_id": rel.get("subagent_id") or "",
        "turn_count": int(rel.get("turn_count") or 0),
        "last_task_id": rel.get("last_task_id") or "",
        "selectable_models": _build_mcp_selectable_catalog(state),
        "selectable_efforts": ["auto", "low", "medium", "high", "max"],
        "selectable_feature_modes": ["auto", *ga.FEATURE_MODE_MAP.keys()],
    }


def _tool_relay_chat(args: dict[str, Any]) -> dict[str, Any]:
    """Relay the main agent's prompt to the Gemini Web conversation and model bound to the session key."""
    _cleanup_expired_tasks()
    user_prompt = str(args.get("prompt") or "").strip()
    if not user_prompt:
        raise ValueError("Missing required parameter `prompt`.")

    state, cookie_str = _load_auth_or_auto_refresh()
    if not state.get("logged_in"):
        raise RuntimeError("Sign-in is required or the cookies have expired. Run `agx login` in your terminal to connect Chrome.")

    raw_sk = str(args.get("session_key") or "default").strip()
    m_override, e_override = _parse_mcp_model_and_effort(args.get("model"), args.get("effort"), state)
    f_override = _validate_mcp_feature_arg(args.get("feature_mode"), state)
    sub_id_arg = str(args.get("subagent_id") or "").strip() if args.get("subagent_id") is not None else None

    bind_conv = str(args.get("bind_conversation") or "").strip()
    resolved_bind: dict[str, Any] | None = None
    if bind_conv:
        resolved_bind = isup.resolve_conversation_target(bind_conv, state, cookie_str, load_turns=True, history_limit=2)

    persist_model = bool(args.get("persist_model", True))
    enable_hook = args.get("relay_enabled")
    def_to = ga._get_effective_stream_timeout()
    timeout_s = max(MIN_TIMEOUT_SECONDS, min(int(args.get("timeout", def_to) or def_to), MAX_TIMEOUT_SECONDS))
    wait_s = max(0.0, min(float(args.get("wait_seconds", 25.0) if args.get("wait_seconds") is not None else 25.0), MAX_WAIT_SECONDS))

    with _relay_flock(raw_sk) as sk:
        rel = _read_relay_unlocked(sk)

        # Check for a running or paused prior task unless the context is being reset or rebound.
        prev_tid = str(rel.get("last_task_id") or "").strip()
        bypass_prev = bool(args.get("reset_context", False)) or (resolved_bind is not None)
        if prev_tid and not bypass_prev and TASK_ID_RE.fullmatch(prev_tid):
            with _task_flock(prev_tid):
                prev_t = _read_task_unlocked(prev_tid)
                if prev_t is not None:
                    prev_t = _reconcile_task_unlocked(prev_tid, prev_t)
                    p_status = str(prev_t.get("status") or "")
                    if p_status == "running":
                        raise RuntimeError(
                            f"The previous task ({prev_tid}) is still running remotely. Call agx_task_status(task_id='{prev_tid}', wait_seconds=25) to wait, or call agx_task_cancel before sending a new message."
                        )
                    if p_status in ("needs_approval", "needs_input"):
                        _apply_task_to_relay_unlocked(rel, prev_t)
                        _write_relay_unlocked(sk, rel)
                        raise RuntimeError(
                            f"This session is waiting for a response to an interaction card ({p_status}, task_id='{prev_tid}'). Show the card to the user, then call agx_task_reply(task_id='{prev_tid}', ...) with the response."
                        )
                    # Merge remote IDs from the previous task under the relay lock to cover the gap between worker locks.
                    _apply_task_to_relay_unlocked(rel, prev_t)

        if bool(args.get("reset_context", False)):
            rel["conversation_id"] = ""
            rel["parent_request_id"] = ""
            rel["parent_response_id"] = ""
            rel["last_task_id"] = ""
            rel["last_synced_marker"] = ""
            rel["turn_count"] = 0
            rel["context_generation"] = uuid.uuid4().hex[:12]

        if resolved_bind is not None:
            rel["conversation_id"] = str(resolved_bind["conversation_id"])
            rel["parent_request_id"] = str(resolved_bind.get("parent_request_id") or "")
            rel["parent_response_id"] = str(resolved_bind.get("parent_response_id") or "")
            rel["last_task_id"] = ""
            rel["last_synced_marker"] = ""
            rel["turn_count"] = 0
            rel["context_generation"] = uuid.uuid4().hex[:12]

        if persist_model:
            if m_override is not None:
                rel["model"] = m_override
            if e_override is not None:
                rel["effort"] = e_override
            if f_override is not None:
                rel["feature_mode"] = f_override

        if enable_hook is not None:
            rel["relay_enabled"] = bool(enable_hook)
        if sub_id_arg and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", sub_id_arg):
            rel["subagent_id"] = sub_id_arg

        defaults = ga.get_effective_defaults(state)
        eff_model = m_override or str(rel.get("model") or defaults.get("model") or "auto")
        eff_effort = e_override or str(rel.get("effort") or defaults.get("effort") or "auto")
        eff_feature = f_override or str(rel.get("feature_mode") or defaults.get("feature_mode") or "remy")
        if not rel.get("model"):
            rel["model"] = eff_model
        if not rel.get("effort"):
            rel["effort"] = eff_effort
        try:
            cat_d, _, mid_d = ga.resolve_model_spec(eff_model, "", state)
            rel["model_display"] = ga.format_model_display(cat_d, mid_d, state)
        except ValueError:
            rel["model_display"] = eff_model

        conv_id = str(rel.get("conversation_id") or "")
        parent_req_id = str(rel.get("parent_request_id") or "")
        parent_resp_id = str(rel.get("parent_response_id") or "")
        ctx_gen = str(rel.get("context_generation") or "")
        if not ctx_gen:
            ctx_gen = uuid.uuid4().hex[:12]
            rel["context_generation"] = ctx_gen

        # Include prior context only on the first turn of a remote conversation to avoid duplicating history.
        prompt_sections: list[str] = []
        prior_ctx = str(args.get("prior_context") or "").strip()
        if prior_ctx and not conv_id:
            prompt_sections.append(f"[Prior Host Conversation Context]\n{prior_ctx}")
        local_ctx = str(args.get("local_context") or "").strip()
        if local_ctx:
            prompt_sections.append(f"[Host Workspace / Local Tool Context]\n{local_ctx}")
        prompt_sections.append(user_prompt)
        composed_prompt = "\n\n".join(prompt_sections)

        task_id = f"gt_{int(time.time())}_{uuid.uuid4().hex[:8]}"
        worker_token = uuid.uuid4().hex
        now_iso = _utc_now_iso()
        task_doc: dict[str, Any] = {
            "task_id": task_id,
            "status": "running",
            "created_at": now_iso,
            "updated_at": now_iso,
            "round_started_ts": time.time(),
            "worker_pid": 0,
            "worker_token": worker_token,
            "relay_session_key": sk,
            "relay_generation": ctx_gen,
            "conversation_id": conv_id,
            "parent_request_id": parent_req_id,
            "parent_response_id": parent_resp_id,
            "pending_request": {
                "prompt": composed_prompt,
                "conversation_target": conv_id,
                "model": eff_model,
                "effort": eff_effort,
                "transport": None,
                "feature_mode": eff_feature,
                "timeout": timeout_s,
            },
            "rounds": [],
            "live_thoughts": [],
            "live_statuses": [],
            "live_text_preview": "",
            "errors": [],
        }

        with _task_flock(task_id):
            _write_task_unlocked(task_id, task_doc)
            pid = _spawn_detached_worker(task_id, worker_token)
            task_doc["worker_pid"] = pid
            _write_task_unlocked(task_id, task_doc)

        rel["last_task_id"] = task_id
        _write_relay_unlocked(sk, rel)

    if wait_s > 0:
        task_doc = _wait_task_briefly(task_id, wait_s)

    view = _public_task_view(task_doc)
    view["session_key"] = sk
    view["selected_model"] = eff_model
    view["selected_effort"] = eff_effort
    view["selected_feature_mode"] = eff_feature
    return view


def _tool_task_cancel(args: dict[str, Any]) -> dict[str, Any]:
    tid = _validate_task_id(str(args.get("task_id") or ""))
    killed = False
    with _task_flock(tid):
        task = _read_task_unlocked(tid)
        if task is None:
            raise ValueError(f"Task not found: {tid}")
        pid = int(task.get("worker_pid") or 0)
        if os.name == "nt" and pid > 1:
            killed = agx_platform.worker_event_exists(pid, tid, cancel=True)
        elif pid > 1 and _is_expected_worker_alive(pid, tid):
            try:
                pgid = os.getpgid(pid)
                if pgid == pid and pgid != os.getpgrp():
                    os.killpg(pgid, signal.SIGTERM)
                else:
                    os.kill(pid, signal.SIGTERM)
                killed = True
            except OSError:
                pass
        task["status"] = "cancelled"
        task["worker_pid"] = 0
        task["worker_token"] = uuid.uuid4().hex  # Prevent the previous worker from writing back after cancellation.
        task["updated_at"] = _utc_now_iso()
        _write_task_unlocked(tid, task)
    return {"task_id": tid, "status": "cancelled", "signal_sent": killed}


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "agx_auth_status",
        "description": "Check local AGX sign-in, cookie health, defaults, and models available to the current Gemini Web account. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "verify": {"type": "boolean", "description": "Refresh session data online and verify sign-in.", "default": False},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    },
    {
        "name": "agx_conversations_list",
        "description": "List the account's Gemini Web conversations with optional filtering and pagination. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 25, "description": "Number of conversations per page."},
                "include_all": {"type": "boolean", "default": True, "description": "Include regular Gemini Web conversations as well as Agent conversations."},
                "query": {"type": "string", "description": "Filter by a substring of the title or conversation ID."},
                "page_token": {"type": "string", "description": "The next_page_token returned by the previous page."},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    },
    {
        "name": "agx_conversation_read",
        "description": "Read a Gemini Web conversation, including parent IDs, code blocks, and interaction cards. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation": {"type": "string", "description": "Conversation ID (c_xxx), gemini.google.com conversation URL, or share.gemini.google link."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8, "description": "Number of recent turns to fetch."},
                "max_chars_per_turn": {"type": "integer", "minimum": 200, "maximum": 30000, "default": 4000, "description": "Maximum characters of response text per turn."},
                "include_thoughts": {"type": "boolean", "default": False, "description": "Include summaries of the model's thinking."},
            },
            "required": ["conversation"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    },
    {
        "name": "agx_task_start",
        "description": "Start or continue a Gemini Web Agent task asynchronously and return a task ID. Tasks can outlive the stdio process.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Task description or question."},
                "conversation": {"type": "string", "description": "Conversation to continue. Accepts a c_xxx ID, Gemini Web URL, or share link."},
                "model": {"type": "string", "description": "Model alias (carbon, neon, hydrogen, or auto). Defaults to the global AGX setting."},
                "effort": {"type": "string", "description": "Thinking effort (auto, low, medium, high, or max)."},
                "feature_mode": {"type": "string", "enum": ["auto", "remy", "janus", "vesper", "chat"], "description": "Agent mode. Use auto for detection, remy for the standard sandbox, janus for device control, or chat for a regular Web conversation."},
                "transport": {"type": "string", "enum": ["http", "webchannel"], "description": "Transport to use."},
                "timeout": {"type": "integer", "minimum": 30, "maximum": 3600, "default": 600, "description": "Stream idle timeout in seconds. Receiving text or thinking updates resets the timer."},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 25, "default": 0, "description": "Seconds to wait after starting. Set to 0 to return immediately."},
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "agx_task_status",
        "description": "Read task progress and results or list recent local tasks. Statuses are running, needs_input, needs_approval, completed, failed, and cancelled.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID. Omit to list recent tasks."},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 25, "default": 0, "description": "Seconds to wait for a status change, up to 25."},
                "max_text_chars": {"type": "integer", "minimum": 500, "maximum": 60000, "default": 16000, "description": "Maximum characters of response text."},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "agx_task_reply",
        "description": "Continue a task, answer a type-151 questionnaire, or respond to a type-154 action card after explicit user confirmation with user_confirmed=true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Target task ID."},
                "prompt": {"type": "string", "description": "Follow-up message."},
                "questionnaire_answers": {"type": "array", "items": {"type": "string"}, "description": "Ordered answers to a type-151 questionnaire."},
                "action_choice": {"type": "string", "description": "Exact button value or label from the type-154 action confirmation card."},
                "user_confirmed": {"type": "boolean", "default": False, "description": "Set to true only after showing the user the full risk warning and exact command and obtaining explicit approval."},
                "elicitation_index": {"type": "integer", "minimum": 1, "description": "One-based index of a suggested follow-up."},
                "model": {"type": "string", "description": "Override the model for this turn (carbon, neon, hydrogen, or auto)."},
                "effort": {"type": "string", "description": "Override thinking effort for this turn (auto, low, medium, high, or max)."},
                "feature_mode": {"type": "string", "enum": ["auto", "remy", "janus", "vesper", "chat"], "description": "Override the Agent mode."},
                "transport": {"type": "string", "enum": ["http", "webchannel"], "description": "Override the transport."},
                "timeout": {"type": "integer", "minimum": 30, "maximum": 3600, "description": "Override the stream idle timeout for this turn, in seconds."},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 25, "default": 0, "description": "Seconds to wait for the result."},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "agx_task_cancel",
        "description": "Stop a running background task and retain saved conversation IDs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "ID of the task to stop."},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "agx_mcp_model",
        "description": "List relay models (4 Carbon, 4 Neon, 4 Hydrogen, Auto), change model and effort for a session or globally, toggle relay, or reset remote conversation context.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_key": {"type": "string", "default": "default", "description": "Host session key. Use the host conversationId to give each session its own context and model."},
                "model": {"type": "string", "description": "Model alias (e.g. carbon, neon, hydrogen, auto, carbon-max, or neon-xhigh) or 16-character mode ID. Omit to query the current model."},
                "effort": {"type": "string", "description": "Thinking effort (auto, low, medium, high, or max)."},
                "feature_mode": {"type": "string", "enum": ["auto", "remy", "janus", "vesper", "chat"], "description": "Agent mode."},
                "relay_enabled": {"type": "boolean", "description": "Enable or disable the automatic subagent relay hook for this host session."},
                "subagent_id": {"type": "string", "description": "Subagent conversationId to reuse for relay in later turns."},
                "reset_context": {"type": "boolean", "default": False, "description": "Clear the bound remote conversation and retain the selected model."},
                "bind_conversation": {"type": "string", "description": "Bind this relay session to a Gemini Web conversation by ID, URL, or share link."},
                "update_global": {"type": "boolean", "default": False, "description": "Also save the model settings as global defaults."},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    },
    {
        "name": "agx_relay_chat",
        "description": "Relay a message to the Gemini Web conversation bound to session_key using the configured model and effort. Waits up to 25 seconds by default. If still running, returns a task ID to poll with agx_task_status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "The user's message or the main agent's local tool results for this turn."},
                "session_key": {"type": "string", "default": "default", "description": "Host session key. Use the host conversationId to preserve context across turns."},
                "prior_context": {"type": "string", "description": "Summary of earlier host turns when starting a relay. Used only before a remote conversation is established."},
                "local_context": {"type": "string", "description": "Relevant workspace snippets, diffs, or command output supplied by the main agent."},
                "model": {"type": "string", "description": "Change or override the session model (carbon, neon, hydrogen, or auto)."},
                "effort": {"type": "string", "description": "Change or override thinking effort (auto, low, medium, high, or max)."},
                "feature_mode": {"type": "string", "enum": ["auto", "remy", "janus", "vesper", "chat"], "description": "Agent mode."},
                "persist_model": {"type": "boolean", "default": True, "description": "Save the supplied model or effort as session defaults for future turns."},
                "relay_enabled": {"type": "boolean", "description": "Update the session's persistent relay state."},
                "subagent_id": {"type": "string", "description": "Record the relay subagent's conversationId for reuse with send_message on the next turn."},
                "bind_conversation": {"type": "string", "description": "Bind to an existing Gemini Web conversation by ID, URL, or share link."},
                "reset_context": {"type": "boolean", "default": False, "description": "Reset remote context and start a new conversation."},
                "timeout": {"type": "integer", "minimum": 30, "maximum": 3600, "default": 600, "description": "Background stream idle timeout in seconds."},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 25, "default": 25, "description": "Seconds to wait for the response. Defaults to 25."},
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    },
]

READONLY_TOOL_NAMES: frozenset[str] = frozenset({
    "agx_auth_status",
    "agx_conversations_list",
    "agx_conversation_read",
    "agx_task_status",
})

_TOOL_HANDLERS = {
    "agx_auth_status": _tool_auth_status,
    "agx_conversations_list": _tool_conversations_list,
    "agx_conversation_read": _tool_conversation_read,
    "agx_task_start": _tool_task_start,
    "agx_task_status": _tool_task_status,
    "agx_task_reply": _tool_task_reply,
    "agx_task_cancel": _tool_task_cancel,
    "agx_mcp_model": _tool_mcp_model,
    "agx_relay_chat": _tool_relay_chat,
}


def _emit_jsonrpc(payload: dict[str, Any]) -> None:
    wire = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    sys.stdout.write(wire)
    sys.stdout.flush()


def _handle_jsonrpc_message(msg: dict[str, Any], *, readonly: bool = False) -> dict[str, Any] | None:
    msg_id = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    # JSON-RPC notifications have no ID and receive no response.
    if msg_id is None:
        return None

    if method == "initialize":
        client_ver = str(params.get("protocolVersion") or "").strip()
        chosen_ver = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
        mode_note = " (this session is read-only)" if readonly else ""
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": chosen_ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    f"Use AGX MCP to access the signed-in Gemini Web Agent{mode_note}. "
                    "For long tasks, use agx_task_start and poll with agx_task_status. "
                    "If a type-154 card returns needs_approval, show the user the full warning and exact command. Obtain explicit approval before calling agx_task_reply(user_confirmed=true)."
                ),
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        visible_tools = (
            [t for t in TOOL_DEFINITIONS if t["name"] in READONLY_TOOL_NAMES]
            if readonly
            else TOOL_DEFINITIONS
        )
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": visible_tools}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments")
        if tool_args is None:
            tool_args = {}
        if not isinstance(tool_args, dict):
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "Invalid arguments: expected a JSON object."}],
                },
            }
        if readonly and tool_name not in READONLY_TOOL_NAMES:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "isError": True,
                    "content": [{
                        "type": "text",
                        "text": f"The token or remote gateway is read-only. Tool `{_redact_diagnostic(tool_name)}` requires write access.",
                    }],
                },
            }
        handler = _TOOL_HANDLERS.get(tool_name)
        if handler is None:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Unknown tool: {_redact_diagnostic(tool_name)}"},
            }
        try:
            result_obj = handler(tool_args)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "isError": False,
                    "content": [{"type": "text", "text": json.dumps(result_obj, ensure_ascii=False, indent=2)}],
                    "structuredContent": result_obj,
                },
            }
        except Exception as exc:  # noqa: BLE001
            err_msg = _redact_diagnostic(f"{type(exc).__name__}: {exc}")
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": err_msg}],
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {_redact_diagnostic(method)}"},
    }


def serve_stdio() -> int:
    """Run the MCP server over stdio JSON-RPC 2.0, reserving stdout for protocol messages."""
    for raw_line in sys.stdin:
        line = raw_line.lstrip("\ufeff").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            _emit_jsonrpc({
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            })
            continue
        if isinstance(msg, list):
            for item in msg:
                if isinstance(item, dict):
                    resp = _handle_jsonrpc_message(item)
                    if resp is not None:
                        _emit_jsonrpc(resp)
        elif isinstance(msg, dict):
            resp = _handle_jsonrpc_message(msg)
            if resp is not None:
                _emit_jsonrpc(resp)
    return 0
