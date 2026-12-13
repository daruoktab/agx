"""Opt-in stdio adapter for the shared Antigravity Desktop/CLI sign-in."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import agx_guard
from routing import Blocked, Profile, Router


ENTRY = Path(__file__).resolve().with_name("private_runtime.py")
AGY = Path.home() / "AppData/Local/agy/bin/agy.exe"
WEB_ORIGIN = "https://gemini.google.com"
PROBE = Path(__file__).with_name("probe.py")
WEB_TOOLS = frozenset(("agx_task_start", "agx_task_reply", "agx_relay_chat",
                       "agx_conversations_list", "agx_conversation_read", "agx_mcp_model"))
LOCAL_TOOLS = frozenset(("agx_auth_status", "agx_task_status", "agx_task_cancel"))
NO_PROFILE = "No matching protected AGX profile. Enroll the same signed-in account first."


def child_env():
    # Do not pass unrelated API keys, tokens or proxy settings into children.
    keys = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP",
            "TMPDIR", "USERPROFILE", "HOME", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA",
            "HOMEDRIVE", "HOMEPATH", "USERNAME", "USERDOMAIN", "PROGRAMFILES", "SYSTEMDRIVE"}
    return {k: v for k, v in os.environ.items() if k.upper() in keys}


def host_id(command=(str(AGY),)) -> str:
    """Use only the CLI's public status command. Never expose its raw output."""
    try:
        status = subprocess.run(
            [*command, "login", "--status"], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5,
            env={**child_env(), "NO_COLOR": "1"}, cwd=Path(command[0]).parent,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise Blocked("Antigravity login status unavailable.") from None
    if status.returncode == 1:
        raise Blocked("Antigravity is signed out or its session is unavailable.")
    owner = agx_guard.parse_host(status.stdout)
    if status.returncode != 0 or not owner:
        raise Blocked("Could not confirm a single Google OAuth account in Antigravity.")
    return owner


def default_home() -> Path:
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return Path(os.environ.get("AGX_HOME") or xdg / "agx").expanduser().resolve()


def vault() -> Path:
    return Path.home() / ".config" / "agx-follow-host"


@dataclass(frozen=True)
class Binding:
    home: Path
    owner: str
    account_id: str
    slot: str
    cookie_version: tuple[int, int, int]


def linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def resolve(root: Path, owner: str) -> Binding:
    """Select one explicitly signed-in home. Ignore unrelated or invalid caches."""
    if linked(root):
        raise Blocked("Linked profile directory rejected.")
    profiles = root / "profiles"
    homes = [root]
    if profiles.is_dir() and not linked(profiles):
        homes.extend(p for p in profiles.iterdir() if p.is_dir() and not linked(p))
    candidates = []
    for home in homes:
        cache = home / "state.dpapi"
        cookie = home / "cookie.dpapi"
        if linked(cache) or linked(cookie) or not cache.is_file():
            continue
        metadata = agx_guard.read_protected_profile(str(cache))
        if not metadata or metadata[0] != owner or not cookie.is_file():
            continue
        _, account_id, slot = metadata
        stat = cookie.stat()
        profile = Profile(owner, slot, stat.st_size > 0)
        candidates.append((profile, Binding(home, owner, account_id, slot,
                                             (stat.st_ino, stat.st_mtime_ns, stat.st_size))))
    if not candidates:
        raise Blocked(NO_PROFILE)
    Router().select((item[0] for item in candidates), host=owner)
    return candidates[0][1]  # Router rejects duplicates.


def enroll(source, root, identify=host_id):
    """Explicit one-time enrollment. The adapter never falls back to a plaintext home."""
    owner = identify()
    state, cookie = source / "session_state.json", source / "cookie.txt"
    if any(linked(p) for p in (source, state, cookie, root, root / "profiles")):
        raise Blocked("Linked paths are not accepted.")
    info = agx_guard.read_profile(str(state))
    if not info or info[0] != owner:
        raise Blocked("The current AGX and Antigravity accounts must match.")
    if not cookie.is_file() or not 0 < cookie.stat().st_size <= 1024 * 1024:
        raise Blocked("Local AGX session unavailable.")
    profiles = root / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    # Stage outside profile discovery. Publish only after checking both identities again.
    with TemporaryDirectory(prefix="enroll-", dir=root) as tmp:
        staging = Path(tmp)
        for path, purpose in ((state, "state"), (cookie, "cookie")):
            (staging / (purpose + ".dpapi")).write_bytes(agx_guard.seal_profile_file(str(path), purpose))
        binding = resolve(staging, owner)
        if binding.account_id != info[1] or binding.slot != info[2] or identify() != owner:
            raise Blocked("Account changed during enrollment.")
        verify_web(binding)
        if identify() != owner:
            raise Blocked("Antigravity changed during verification.")
        # A fixed per-owner location prevents two concurrent enrollments from winning.
        target = profiles / owner
        if target.exists():
            raise Blocked("This account already has a protected profile. No files changed.")
        staging.rename(target)


def runtime(home, entry, *args, data=""):
    # Never change AGX_HOME on a running server. A detached worker inherits this
    # child's profile even if the host switches before the worker completes.
    env = child_env()
    env.update(AGX_HOME=str(home), AGX_ORIGIN=WEB_ORIGIN,
               AGX_PA_HOST="https://geminiweb-pa.clients6.google.com")
    return subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", str(entry), *args],
        cwd=ENTRY.parent, env=env, encoding="utf-8", input=data,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=90,
    )


def verify_web(binding):
    # Ask AGX to sync separately. A stale slot must not overwrite the owner's history.
    with TemporaryDirectory(prefix="agx-verify-", dir=binding.home) as tmp:
        output = runtime(tmp, PROBE, str(binding.home / "cookie.dpapi"), binding.slot)
        identity = json.loads(output.stdout)
        if (not identity or identity[0] != binding.owner or identity[2] != binding.slot
                or (binding.account_id and identity[1] != binding.account_id)):
            raise Blocked("Gemini Web identity changed. Reconnect the matching AGX profile.")


def invoke(home: Path, message: dict) -> dict:
    result = runtime(home, ENTRY, "mcp-serve", data=json.dumps(message) + "\n")
    return json.loads(result.stdout)


class FollowHost:
    def __init__(self, root, discovery, identify=host_id, backend=invoke):
        self.root, self.discovery = root, discovery
        self.identify, self.backend = identify, backend

    def current(self):
        return resolve(self.root, self.identify())

    def check(self, expected):
        if self.current() != expected:
            raise Blocked("The active account changed. Previous results are hidden. Check task status before retrying.")

    def handle(self, request):
        if not isinstance(request, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
        if request.get("id") is None:
            return None
        try:
            if request.get("method") != "tools/call":
                # Initialize, ping and tools/list never need a user's profile.
                return self.backend(self.discovery, request)
            binding = self.current()
            params = request.get("params")
            if not isinstance(params, dict):
                raise Blocked("Invalid tool request.")
            name = params.get("name")
            args = params.get("arguments", {})
            if not isinstance(name, str) or not isinstance(args, dict) or name not in WEB_TOOLS | LOCAL_TOOLS:
                raise Blocked("Unknown AGX tool or invalid arguments.")
            if agx_guard.reject_secrets(json.dumps(args, ensure_ascii=False)):
                raise Blocked("Potential credentials in request. Remove them before sending.")
            if name in WEB_TOOLS or (name == "agx_auth_status" and args.get("verify")):
                verify_web(binding)
                self.check(binding)
                if name == "agx_auth_status":
                    # Already verified without writing session data. Do not repeat an in-place sync.
                    request = {**request, "params": {**params, "arguments": {"verify": False}}}
            result = self.backend(binding.home, request)
            self.check(binding)
            if agx_guard.reject_secrets(json.dumps(result, ensure_ascii=False)):
                raise Blocked("Potential credentials in response. Output withheld.")
            return result
        except Blocked as exc:
            reason = str(exc)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            reason = "AGX status or request failed. Check the account and task status before retrying."
        return {"jsonrpc": "2.0", "id": request["id"], "result": {
            "isError": True, "content": [{"type": "text", "text": reason}],
            "structuredContent": {"logged_in": False, "relay_enabled": False, "locked": True},
        }}


def serve(adapter, source, sink):
    for line in source:
        if not line.strip():
            continue
        try:
            requests = json.loads(line)
        except ValueError:
            requests = None
        for request in requests if isinstance(requests, list) else [requests]:
            response = adapter.handle(request)
            if response is not None:
                print(json.dumps(response), file=sink, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--serve", action="store_true", help="Start the experimental MCP stdio adapter.")
    group.add_argument("--enroll", action="store_true", help="Protect an existing, matching AGX session.")
    args = parser.parse_args()
    if args.serve:
        with TemporaryDirectory(prefix="agx-discovery-") as tmp:
            serve(FollowHost(vault(), Path(tmp)), sys.stdin, sys.stdout)
        return 0
    try:
        if args.enroll:
            enroll(default_home(), vault())
            print("AGX | protected profile created | original session unchanged")
            return 0
        owner = host_id()
        print("Antigravity | signed in")
        resolve(vault(), owner)
        print("AGX | matching local session found | web access not tested")
        return 0
    except Blocked as exc:
        print(f"Paused | {exc}")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        print("Paused | Could not read AGX session metadata.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
