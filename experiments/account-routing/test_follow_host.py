"""Simulate the CLI status contract and test AGX with loopback only."""
import io
import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import agx_guard
from follow_host import Blocked, FollowHost, enroll, host_id, resolve, serve
from lab import GROVE, RIVER, sandbox


def cli(email):
    return f"Signed in as {email} (Google OAuth).\n"


class HostFormatTests(unittest.TestCase):
    def test_status_subprocess(self):
        script = ("import sys; assert sys.argv[1:] == ['login','--status']; "
                  "print('Signed in as River@Example.Invalid (Google OAuth).')")
        self.assertEqual(host_id((sys.executable, "-I", "-c", script)), agx_guard.email_id("river@example.invalid"))

    def test_no_fallback_on_invalid_identity(self):
        for code, output in [
            (1, cli("river@example.invalid")), (0, cli("a...b@example.invalid")),
            (0, cli("a@example.invalid") + cli("b@example.invalid")),
            (0, "Signed in with an API key"), (0, "Signed in"), (2, ""),
        ]:
            with self.subTest(output=output), patch("follow_host.subprocess.run") as run:
                run.return_value = subprocess.CompletedProcess([], code, output.encode(), b"")
                with self.assertRaises(Blocked):
                    host_id()

    def test_timeout(self):
        with patch("follow_host.subprocess.run", side_effect=subprocess.TimeoutExpired("agy", 5)):
            with self.assertRaises(Blocked):
                host_id()


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.lab = self.enterContext(sandbox())
        for home in self.lab.homes.values():
            (home / "cookie.txt").write_text("test=offline", encoding="utf-8")
            (home / "state.dpapi").write_bytes(agx_guard.protect((home / "session_state.json").read_bytes(), "state"))
            (home / "cookie.dpapi").write_bytes(agx_guard.protect(b"test=offline", "cookie"))
        # Use a subprocess stub, never the installed agy or real account data.
        self.status = self.lab.root / "simulated-status.txt"
        self.cli = (sys.executable, "-I", "-c",
                    "import sys,pathlib; assert sys.argv[2:]==['login','--status']; "
                    "s=pathlib.Path(sys.argv[1]).read_text(); print(s); sys.exit(0 if s else 1)",
                    str(self.status))
        self.adapter = FollowHost(self.lab.root, self.lab.empty, identify=lambda: host_id(self.cli))
        self.enterContext(patch("follow_host.WEB_ORIGIN", f"http://127.0.0.1:{self.lab.web.server_port}"))
        self.login(RIVER)
        self.enterContext(patch.dict(os.environ, {
            "AGX_ORIGIN": f"http://127.0.0.1:{self.lab.web.server_port}",
            "NO_PROXY": "127.0.0.1", "ALL_PROXY": "http://127.0.0.1:1",
            "HOME": str(self.lab.root), "USERPROFILE": str(self.lab.root),
            "CURL_HOME": str(self.lab.root), "APPDATA": str(self.lab.root),
            "LOCALAPPDATA": str(self.lab.root), "GEMINI_COOKIE": "unwanted=ignore",
            "AGX_HOME": str(self.lab.empty), "AGX_AUTHUSER": "99",
        }))

    def login(self, owner):
        email = owner.removeprefix("sample-") + "@example.invalid"
        self.status.write_text(cli(email) if owner else "", encoding="ascii")

    def ask(self, tool="agx_auth_status", **args):
        if tool == "agx_task_start":
            args.update(prompt="Offline AGX routing test", transport="http", wait_seconds=10)
        return self.adapter.handle({"jsonrpc": "2.0", "id": 11, "method": "tools/call",
                                    "params": {"name": tool, "arguments": args}})["result"]

    def test_desktop_cli_login_switch_logout_and_return(self):
        for owner, slot in [(RIVER, "1"), ("", None), (GROVE, "0"), ("missing", None), (RIVER, "1")]:
            self.login(owner)
            result = self.ask()
            if slot is None:
                self.assertTrue(result["isError"])
                self.assertEqual(result["structuredContent"], {
                    "locked": True, "logged_in": False, "relay_enabled": False,
                })
            else:
                self.assertFalse(result["isError"], result)
                self.assertEqual(result["structuredContent"]["authuser"], slot)
                self.assertEqual(result["structuredContent"]["cookie_keys"], 1)
        self.assertEqual(self.lab.web.calls, [])

    def test_discovery_works_signed_out_but_requests_stop(self):
        self.login("")
        sink = io.StringIO()
        serve(self.adapter, io.StringIO('{"method":"tools/list","id":1}\n'), sink)
        tools = json.loads(sink.getvalue())["result"]["tools"]
        self.assertIn("agx_task_start", [t["name"] for t in tools])
        self.assertTrue(self.ask("agx_task_start")["isError"])
        self.assertFalse(self.lab.web.calls)

    def test_invalid_and_duplicate_profiles(self):
        home = self.lab.homes[RIVER]
        state = home / "session_state.json"
        original = state.read_text(encoding="utf-8")
        duplicate = self.lab.root / "state.dpapi"
        (self.lab.root / "cookie.dpapi").write_bytes(agx_guard.protect(b"test=duplicate", "cookie"))
        duplicate.write_bytes(agx_guard.protect(original.encode(), "state"))
        with self.assertRaisesRegex(Blocked, "unique"):
            self.adapter.current()
        duplicate.write_text("{}", encoding="utf-8")
        for invalid in ("{", "[]", json.dumps({**json.loads(original), "logged_in": False})):
            (home / "state.dpapi").write_bytes(agx_guard.protect(invalid.encode(), "state"))
            self.assertTrue(self.ask()["isError"])
        self.assertFalse(self.lab.web.calls)

    def test_default_home_supported(self):
        root = self.lab.homes[RIVER]
        owner = agx_guard.email_id("river@example.invalid")
        self.assertEqual(resolve(root, owner).home, root)
        (root / "cookie.dpapi").write_bytes(b"")
        with self.assertRaises(Blocked):
            resolve(root, owner)

    def test_wrong_web_account_never_receives_prompt(self):
        self.lab.web.accounts["1"] = GROVE
        result = self.ask("agx_task_start")
        self.assertTrue(result["isError"])
        self.assertIn("identity changed", result["content"][0]["text"])
        self.assertFalse(self.lab.web.calls)
        self.assertEqual(self.adapter.current().home, self.lab.homes[RIVER])

    def test_explicit_enrollment_protects_files_and_leaves_source_untouched(self):
        root = self.lab.root / "vault"
        source = self.lab.homes[RIVER]
        status = self.adapter.identify
        before = (source / "session_state.json").read_bytes()
        with self.assertRaises(Blocked):
            enroll(self.lab.homes[GROVE], root, status)
        enroll(source, root, status)
        self.assertEqual((source / "session_state.json").read_bytes(), before)
        vault = resolve(root, status()).home
        self.assertEqual({p.name for p in vault.iterdir()}, {"cookie.dpapi", "state.dpapi"})
        for p in vault.iterdir():
            for marker in (b"test=offline", b"river@example.invalid", b"graphql_xsrf"):
                self.assertNotIn(marker, p.read_bytes())
        self.adapter.root = root
        self.assertFalse(self.ask("agx_task_start")["isError"])
        self.assertFalse(self.ask("agx_mcp_model", session_key="samechat", relay_enabled=True)["isError"])
        ledgers = list(vault.glob("mcp_*/*.json"))
        self.assertEqual(len(ledgers), 2)
        for p in ledgers:
            for marker in (b"Offline AGX routing test", b"Mock response", b"relay_enabled", b"worker_token"):
                self.assertNotIn(marker, p.read_bytes())
        with self.assertRaises(Blocked):
            enroll(source, root, status)

    def test_corrupt_protected_session_does_not_fall_back_to_plaintext(self):
        (self.lab.homes[RIVER] / "state.dpapi").write_bytes(b"bad envelope")
        self.assertTrue(self.ask("agx_task_start")["isError"])
        self.assertFalse(self.lab.web.calls)

    def test_switch_while_waiting_hides_old_answer(self):
        self.lab.web.hold_owner = RIVER
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.ask, "agx_task_start")
            try:
                self.assertTrue(self.lab.web.started.wait(8))
                self.login(GROVE)
            finally:
                self.lab.web.release.set()
            result = future.result()
        self.assertTrue(result["isError"])
        self.assertNotIn("Mock response", str(result))
        self.assertEqual(self.ask("agx_task_status")["structuredContent"]["count"], 0)
        self.login(RIVER)
        self.assertEqual(self.ask("agx_task_status")["structuredContent"]["count"], 1)

    def test_real_worker_per_account_without_restarting_adapter(self):
        for owner in (RIVER, GROVE):
            self.login(owner)
            result = self.ask("agx_task_start")
            self.assertFalse(result["isError"], result)
            self.assertEqual(result["structuredContent"]["display_text"], f"Mock response for {owner}")
        self.assertEqual(len(self.lab.web.calls), 2)

    def test_logged_out_blocks_every_tool_and_no_previous_profile_is_read(self):
        self.adapter.current()
        self.login("")
        with patch("follow_host.resolve", side_effect=AssertionError("profile accessed after logout")):
            for name in ("agx_auth_status", "agx_task_status", "agx_task_start", "agx_task_reply",
                         "agx_conversations_list", "agx_conversation_read", "agx_task_cancel",
                         "agx_mcp_model", "agx_relay_chat"):
                result = self.ask(name)
                self.assertTrue(result["isError"])
                self.assertFalse(result["structuredContent"]["logged_in"])
                self.assertNotIn("river", str(result))

    def test_sensitive_content_never_dispatched_or_returned(self):
        secret = "Authorization: Bearer dummy-sensitive-value"
        with patch("follow_host.verify_web") as verify:
            result = self.ask("agx_relay_chat", prompt=secret)
            self.assertTrue(result["isError"])
            verify.assert_not_called()
        self.adapter.backend = lambda *_: {"result": {"text": secret}}
        blocked = self.ask()
        self.assertTrue(blocked["isError"])
        self.assertNotIn("dummy-sensitive-value", repr(blocked))

    def test_logout_before_dispatch_and_during_reply(self):
        with patch("follow_host.verify_web", side_effect=lambda _: self.login("")):
            self.assertTrue(self.ask("agx_task_start")["isError"])
        self.assertFalse(self.lab.web.calls)
        self.login(RIVER)
        def logout(*args):
            self.login("")
            return {"result": {"text": "private-first-answer"}}
        self.adapter.backend = logout
        result = self.ask("agx_task_status")
        self.assertTrue(result["structuredContent"]["locked"])
        self.assertNotIn("private-first-answer", str(result))


if __name__ == "__main__":
    unittest.main(verbosity=2)
