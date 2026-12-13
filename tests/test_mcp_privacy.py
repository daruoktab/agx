"""Offline MCP diagnostic tests with a disposable profile and dummy credentials."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, AGX_HOME=home, GEMINI_COOKIE="", AGX_PROXY=""))
        self.enterContext(patch.dict(sys.modules))
        for name in ("agx_cli", "agx_platform", "interactive_support", "mcp_server"):
            sys.modules.pop(name, None)
        source = str(Path(__file__).resolve().parents[1] / "src")
        self.enterContext(patch.object(sys, "path", [source, *sys.path]))
        import mcp_server

        self.ms = mcp_server
        self.assertEqual(Path(home).resolve(), self.ms.ga.BASE_DIR.resolve())
        self.tid = "dummy_task"
        self.token = "dummy-worker-secret"

    def call_auth(self):
        return self.ms._handle_jsonrpc_message({
            "id": 1, "method": "tools/call",
            "params": {"name": "agx_auth_status", "arguments": {"verify": True}},
        })["result"]

    def test_sync_error_redacted_in_both_response_formats(self):
        with (
            patch.object(self.ms.ga, "load_state", return_value={"logged_in": True}),
            patch.object(self.ms.ga, "load_cookie", return_value="SID=dummy"),
            patch.object(self.ms.ga, "perform_sync", side_effect=RuntimeError('{"SNlM0e": "private"}')),
        ):
            result = self.call_auth()
        self.assertTrue(result["structuredContent"]["sync_error"])
        self.assertNotIn("private", json.dumps(result))

    def test_tool_exception(self):
        for detail in (
            "Cookie: SID=private; other=private", "{'__Secure-1PSID': 'private'}",
            "Authorization: Bearer private", "SAPISIDHASH private", "https://user:private@example.invalid",
            "X-Framework-XSRF-Token: private", "worker_token=private", "access_token=private",
        ):
            with self.subTest(detail=detail), patch.object(self.ms.ga, "load_state", side_effect=RuntimeError(detail)):
                result = self.call_auth()
                self.assertTrue(result["isError"])
                self.assertNotIn("private", json.dumps(result))
        self.assertEqual(self.ms._redact_diagnostic("Please run agx login"), "Please run agx login")

    def test_spawn_discards_process_output(self):
        with patch.object(self.ms.subprocess, "Popen", return_value=Mock(pid=42)) as spawn:
            self.assertEqual(self.ms._spawn_detached_worker(self.tid, self.token), 42)
        for stream in ("stdout", "stderr"):
            self.assertEqual(spawn.call_args.kwargs[stream], subprocess.DEVNULL)
        self.assertNotIn(self.token, spawn.call_args.args[0])
        self.assertEqual(spawn.call_args.kwargs["stdin"], subprocess.PIPE)
        spawn.return_value.stdin.write.assert_called_once_with(self.token.encode() + b"\n")
        spawn.return_value.stdin.close.assert_called_once()
        self.assertFalse(self.ms._task_log_path(self.tid).exists())

    def test_legacy_log_and_errors(self):
        self.ms._task_log_path(self.tid).write_text("private", encoding="utf-8")
        task = self.ms._reconcile_task_unlocked(self.tid, {
            "status": "running", "worker_token": self.token,
            "errors": ["Diagnostic log: private", self.token, "Connection lost"],
        })
        result = json.dumps(self.ms._public_task_view(task))
        self.assertNotIn("private", result)
        self.assertNotIn(self.token, result)
        self.assertIn("Connection lost", result)
        self.assertIn("exited unexpectedly", result)

    def test_worker_failures(self):
        for stream in (
            Mock(return_value={"raw_preview": "private"}),
            Mock(return_value={"stderr_text": "private"}),
            Mock(return_value={"summary": {"errors": [{"code": 403, "details": ["private"]}]}}),
            Mock(side_effect=RuntimeError("worker failure " + self.token)),
        ):
            self.ms._write_task_unlocked(self.tid, {
                "status": "running", "worker_token": self.token, "pending_request": {"prompt": "hello"},
            })
            with (
                patch.object(self.ms, "_load_auth_or_auto_refresh", return_value=({"logged_in": True}, "dummy")),
                patch.object(self.ms.ga, "stream_gemini_turn", stream),
                patch.object(self.ms, "_make_sigterm_cancel_event", return_value=Mock(is_set=lambda: False)),
                patch.object(self.ms.agx_platform, "WorkerEvent", return_value=Mock(is_set=lambda: False), create=True),
                patch.object(sys, "stderr", new_callable=io.StringIO) as stderr,
            ):
                self.assertEqual(self.ms.run_detached_worker(self.tid, self.token), 1)
                stream.assert_called_once()
                self.assertEqual(stderr.getvalue(), "")
            errors = self.ms._read_task_unlocked(self.tid)["errors"]
            self.assertTrue(errors)
            self.assertNotIn("private", json.dumps(errors))
            self.assertNotIn(self.token, json.dumps(errors))

    def test_nested_fields_and_approval_text(self):
        command = "echo token=example"
        view = self.ms._public_task_view({
            "status": "needs_approval", "worker_token": self.token,
            "telemetry": {"raw_preview": "private", "worker_token": "private"},
            "status_updates": [self.token],
            "interactive_prompts": [{"command": command}],
        })
        self.assertNotIn("private", json.dumps(view))
        self.assertNotIn(self.token, json.dumps(view))
        self.assertEqual(view["interactive_prompts"][0]["command"], command)
