"""Regression tests for the retired runtime, built only in temporary storage."""

import http.server
import importlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if os.name != "nt":
    raise unittest.SkipTest("Windows plugin integration tests")
if not (ROOT / "target/release/agx_native.dll").is_file():
    raise unittest.SkipTest("Legacy tests require the optional Rust 1.x runtime build")

def setUpModule():
    global home, DIST, ga, ms
    home = tempfile.TemporaryDirectory(dir=ROOT / "target", prefix="agx test ")
    unittest.addModuleCleanup(home.cleanup)
    unittest.enterModuleContext(patch.dict(
        os.environ, AGX_HOME=home.name, NO_PROXY="127.0.0.1", AGX_PROXY="",
        GEMINI_COOKIE="", AGX_ORIGIN="http://127.0.0.1:1",
    ))
    subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(ROOT / "tests/legacy_fixture.py")],
                   check=True, timeout=15)
    DIST = Path(home.name) / "fixtures"
    unittest.enterModuleContext(patch.object(sys, "path", [str(DIST / "antigravity/runtime"), *sys.path]))
    unittest.enterModuleContext(patch.dict(sys.modules))
    for name in ("agx_cli", "mcp_server", "agx_platform", "interactive_support", "user_config"):
        sys.modules.pop(name, None)
    # Windows locks loaded native libraries until interpreter exit.
    extension = ROOT / "target/release/agx_native.pyd"
    shutil.copyfile(extension.with_suffix(".dll"), extension)
    spec = importlib.util.spec_from_file_location("agx_native", extension)
    sys.modules["agx_native"] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sys.modules["agx_native"])
    ga = importlib.import_module("agx_cli")
    ms = importlib.import_module("mcp_server")


class NativeTests(unittest.TestCase):
    def test_native_parity(self):
        self.assertIsNotNone(ga._native)
        samples = ["", " \t\n", "abc_12345678 + 🌱é", "你好 한국어 かな", "AGX " * 5000]
        for a, b in zip(samples, samples[1:] + samples[:1]):
            with patch.object(ga, "_native", None):
                expected = ga.estimate_gemini_tokens(a), ga._common_prefix_len(a, a + b)
            self.assertEqual((ga.estimate_gemini_tokens(a), ga._common_prefix_len(a, a + b)), expected)

    def test_all_frame_boundaries(self):
        objects = [{"x": ["😃 \\\" ]}", {"y": []}]}, {"z": 3}]
        wire = ")]}'\n" + json.dumps(objects, ensure_ascii=False) + '{"ignored":true}'
        for boundary in range(len(wire) + 1):
            parser = ga.GraphQLArrayStreamParser()
            self.assertIsNotNone(parser.scanner)
            self.assertEqual(parser.push(wire[:boundary]) + parser.push(wire[boundary:]), objects)
            self.assertTrue(parser.done)

    def test_local_curl_stream(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.server.body = self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.end_headers()
                payload = '[{"data":"🌱"},{"data":"ok"}]'.encode()
                self.wfile.write(payload[:12])
                self.wfile.flush()
                time.sleep(0.12)
                self.wfile.write(payload[12:])

        with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
            server.timeout = 5
            thread = threading.Thread(target=server.handle_request, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{server.server_port}/"
            seen = []
            status, _, frames, timeout, err, cancelled = ga._stream_http_raw_callback(
                url, [], "tes 🌱", 3, lambda snap, raw: seen.append(raw)
            )
            thread.join(6)
            self.assertEqual((status, timeout, err, cancelled), ("200", False, "", False))
            self.assertEqual(server.body.decode(), "tes 🌱")
            self.assertEqual(seen, [{"data": "🌱"}, {"data": "ok"}])
            self.assertEqual(seen, frames)


class PackageTests(unittest.TestCase):
    def test_mcp_task_through_worker_and_local_upstream(self):
        class Upstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.server.request_body = self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.end_headers()
                frame = {"phase": "COMPLETED", "turn": {"modelResponses": [{"markdownResponse": "Selesai 🌱"}]}}
                self.wfile.write(json.dumps([{"data": {"generate": frame}}]).encode())

        with tempfile.TemporaryDirectory(dir=home.name) as task_home, http.server.HTTPServer(
            ("127.0.0.1", 0), Upstream
        ) as server:
            server.timeout = 8
            thread = threading.Thread(target=server.handle_request, daemon=True)
            thread.start()
            state = {"logged_in": True, "synced_at": "test", "graphql_xsrf": "offline"}
            Path(task_home, "session_state.json").write_text(json.dumps(state), encoding="utf-8")
            args = {"prompt": "uji worker", "wait_seconds": 10, "transport": "http"}
            request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "agx_task_start", "arguments": args}}
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", DIST / "gemini/runtime/agx_cli.py", "mcp-serve"],
                input=json.dumps(request) + "\n", capture_output=True, encoding="utf-8", timeout=18,
                env={**os.environ, "AGX_HOME": task_home, "AGX_ORIGIN": f"http://127.0.0.1:{server.server_port}"},
                check=True,
            )
            thread.join(9)
            result = json.loads(proc.stdout)["result"]
            self.assertFalse(result["isError"], result)
            task = result["structuredContent"]
            self.assertEqual(task["status"], "completed", task)
            self.assertEqual(task["display_text"], "Selesai 🌱")
            self.assertIn(b"uji worker", server.request_body)

    def test_both_stdio_servers(self):
        for package, manifest, placeholder in [
            ("antigravity", "mcp_config.json", "${PLUGIN_ROOT}"),
            ("gemini", "gemini-extension.json", "${extensionPath}"),
        ]:
            with self.subTest(package=package):
                root = DIST / package
                cfg = json.loads((root / manifest).read_text("utf-8"))
                server, = cfg["mcpServers"].values()
                command = [server["command"], *(a.replace(placeholder, str(root)) for a in server["args"])]
                requests = [
                    {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                    {"method": "notifications/initialized"},
                    {"id": 2, "method": "tools/list"},
                    {"id": 3, "method": "tools/call", "params": {"name": "agx_auth_status"}},
                ]
                wire = "".join(json.dumps({"jsonrpc": "2.0", **r}) + "\n" for r in requests)
                proc = subprocess.run(command, input=wire, cwd=home.name, capture_output=True,
                                      encoding="utf-8", check=True, timeout=12)
                init, listing, auth = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
                self.assertEqual(init["serverInfo"]["name"], "agx-mcp")
                self.assertEqual({t["name"] for t in listing["tools"]}, set(ms._TOOL_HANDLERS))
                self.assertFalse(auth["structuredContent"]["logged_in"])
                self.assertTrue((root / "runtime/agx_native.pyd").is_file())
                self.assertFalse((root / "runtime/cookie.txt").exists())

    def test_commands_and_hook(self):
        for name in ["gemini-web", "gemini-mcp"]:
            command = tomllib.loads((DIST / f"gemini/commands/{name}.toml").read_text("utf-8"))
            self.assertIn("agx_", command["prompt"])
        plugin = DIST / "antigravity"
        hooks = json.loads((plugin / "hooks.json").read_text("utf-8"))
        cmd = next(iter(hooks.values()))["PreInvocation"][0]["command"]
        payload = {"conversationId": "foo", "lastUserInput": "/gemini-web"}
        hook = subprocess.run(cmd, cwd=plugin, input=json.dumps(payload), encoding="utf-8",
                              capture_output=True, check=True, timeout=5)
        self.assertIn("foo", json.loads(hook.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_english_prompts_and_tools(self):
        plugin = DIST / "antigravity"
        self.assertTrue((plugin / "rules/agx-relay.md").is_file())
        for path in [*plugin.rglob("*.md"), plugin / "scripts/pre_invocation.py", plugin / "plugin.json"]:
            self.assertNotRegex(path.read_text("utf-8"), r"[\u4e00-\u9fff]", str(path))
        for method in ("initialize", "tools/list"):
            result = ms._handle_jsonrpc_message({"id": 1, "method": method})
            self.assertNotRegex(json.dumps(result, ensure_ascii=False), r"[\u4e00-\u9fff]")

    def test_hook_scope(self):
        plugin = DIST / "antigravity"
        cmd = [sys.executable, "-I", "-B", "-X", "utf8", plugin / "scripts/pre_invocation.py"]
        with tempfile.TemporaryDirectory(dir=home.name) as isolated:
            def run(prompt, **extra):
                data = {"conversationId": "local_chat", "lastUserInput": prompt, **extra}
                proc = subprocess.run(cmd, input=json.dumps(data), capture_output=True, check=True,
                                      encoding="utf-8", timeout=5, env={**os.environ, "AGX_HOME": isolated})
                return json.loads(proc.stdout)

            self.assertEqual(run("hello"), {})
            relays = Path(isolated) / "mcp_relays"
            relays.mkdir()
            (relays / "local_chat.json").write_text('{"relay_enabled":true}', encoding="utf-8")
            for command in ("/swarm plan", "/agents", "/compact", "/gemini-api-dev"):
                self.assertEqual(run(command), {})
            self.assertEqual(run("hello", parentConversationId="parent"), {})
            self.assertEqual(run("hello", invocationNum=1), {})
            self.assertIn("host_session_key='local_chat'", str(run("hello")))
            self.assertIn("Selector Context", str(run("/gemini-web-off")))

    def test_approval_requires_explicit_boolean(self):
        task = {"status": "needs_approval", "interactive_prompts": [{"kind": "action_card"}]}
        with patch.object(ms, "_read_task_unlocked", return_value=task):
            for invalid in (False, "false", "true", 1, None):
                with self.assertRaises(PermissionError):
                    ms._tool_task_reply({"task_id": "test_approval", "user_confirmed": invalid})

    def test_detached_worker_offline(self):
        tid = "offline_worker"
        nonce = "f" * 32
        with ms._task_flock(tid):
            ms._write_task_unlocked(tid, {"task_id": tid, "status": "running", "worker_token": nonce,
                                          "round_started_ts": time.time(), "pending_request": {}})
            ms._spawn_detached_worker(tid, nonce)
        task = ms._wait_task_briefly(tid, 6)
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["errors"][0], "Task prompt is empty.")

    def test_cross_process_cancellation(self):
        tid = "cancel_worker"
        child = """import agx_platform, os
ev = agx_platform.WorkerEvent("cancel_worker")
print(os.getpid(), flush=True)
raise SystemExit(0 if ev.wait(6) else 1)
"""
        with subprocess.Popen([sys.executable, "-B", "-c", child], cwd=DIST / "gemini/runtime",
                              stdout=subprocess.PIPE, text=True) as proc:
            pid = int(proc.stdout.readline())
            self.assertTrue(ms._is_expected_worker_alive(pid, tid))
            self.assertFalse(ms._is_expected_worker_alive(pid, "other_worker"))
            with ms._task_flock(tid):
                ms._write_task_unlocked(tid, {"task_id": tid, "status": "running", "worker_pid": pid})
            self.assertTrue(ms._tool_task_cancel({"task_id": tid})["signal_sent"])
            self.assertEqual(proc.wait(timeout=7), 0)
        self.assertFalse(ms._is_expected_worker_alive(pid, tid))
