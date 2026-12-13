"""Offline contract and real AGX worker tests. No login or external endpoints."""
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from lab import GROVE, RIVER, sandbox
from routing import Blocked, Mode, Profile, Router


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.profiles = [Profile(RIVER, "1", True), Profile(GROVE, "0", True)]

    def test_follow_host_ignores_order_and_slot_changes(self):
        router = Router()
        self.assertEqual(router.select(reversed(self.profiles), host=RIVER).slot, "1")
        swapped = [Profile(GROVE, "1", True), Profile(RIVER, "0", True)]
        self.assertEqual(router.select(swapped, host=RIVER).slot, "0")

    def test_missing_or_ambiguous_identity_never_defaults_to_first(self):
        for host in ("", " ", "unknown", "1"):
            with self.subTest(host=host), self.assertRaises(Blocked):
                Router().select(self.profiles, host=host)
        with self.assertRaises(Blocked):
            Router().select(self.profiles * 2, host=GROVE)

    def test_manual_requires_explicit_selection_on_each_request(self):
        router = Router(Mode.MANUAL)
        self.assertEqual(router.select(self.profiles, host=RIVER, manual=GROVE).owner, GROVE)
        with self.assertRaises(Blocked):
            router.select(self.profiles, host=RIVER)

    def test_independent_stays_pinned(self):
        router = Router(Mode.INDEPENDENT, GROVE)
        for host in ("", GROVE, RIVER):
            self.assertEqual(router.select(self.profiles, host=host).owner, GROVE)
        with self.assertRaises(Blocked):
            Router(Mode.INDEPENDENT).select(self.profiles, host=GROVE)

    def test_reject_signed_out_and_bad_slots(self):
        for p in (Profile(RIVER, "0", False), Profile(RIVER, "-1", True), Profile(RIVER, "", True)):
            with self.subTest(profile=p), self.assertRaises(Blocked):
                Router().select([p], host=RIVER)


class OfflineMcpTests(unittest.TestCase):
    def setUp(self):
        self.lab = self.enterContext(sandbox())
        self.lab.host = RIVER

    def test_empty_status_and_masked_identity_ignore_inherited_settings(self):
        lab = self.lab
        with patch.dict(os.environ, AGX_HOME=str(lab.homes[GROVE]), GEMINI_COOKIE="TEST=fixture"):
            empty = lab.status(empty=True)
            self.assertIn("Session cache is empty", empty)
            self.assertIn("0 keys", empty)
            self.assertNotIn("Account:", empty)
            self.assertIn("email=*** | authuser=***", lab.status())
            auth = lab.call("agx_auth_status")
            self.assertEqual(auth["account_masked"], "***")
            self.assertEqual(auth["authuser"], "1")
            self.assertEqual(auth["cookie_keys"], 0)
        self.assertFalse(lab.web.calls)

    def test_relay_settings_stay_with_the_owner_for_same_host_chat(self):
        lab = self.lab
        lab.call("agx_mcp_model", relay_enabled=True, model="hydrogen")
        lab.host = GROVE
        other = lab.call("agx_mcp_model")
        self.assertFalse(other["relay_enabled"])
        lab.call("agx_mcp_model", model="carbon")
        lab.host = RIVER
        first = lab.call("agx_mcp_model")
        self.assertTrue(first["relay_enabled"])
        self.assertEqual(first["active_model"], "hydrogen")
        self.assertEqual(first["session_key"], other["session_key"])

    def test_quota_never_rotates_accounts(self):
        lab = self.lab
        lab.exhausted.add(RIVER)
        with self.assertRaisesRegex(Blocked, "limit reached"):
            lab.call("agx_task_start")
        self.assertEqual(lab.host, RIVER)
        self.assertFalse(lab.web.calls)
        lab.host = GROVE
        self.assertEqual(lab.select().owner, GROVE)

    def test_wrong_or_corrupt_cache_blocks_before_dispatch(self):
        lab = self.lab
        path = lab.homes[RIVER] / "session_state.json"
        data = json.loads(path.read_text("utf-8"))
        for override in ({"gaia_id": GROVE}, {"logged_in": False}, {"authuser": "0"},
                         {"rpc_prefix": "/u/0/_/BardChatUi"}, {"graphql_xsrf": "wrong"}):
            path.write_text(json.dumps({**data, **override}), encoding="utf-8")
            with self.subTest(override=override), self.assertRaises(Blocked):
                lab.call("agx_task_start")
        path.write_text("{", encoding="utf-8")
        with self.assertRaises(Blocked):
            lab.call("agx_task_start")
        self.assertFalse(lab.web.calls)

    def test_live_switch_isolates_tasks_and_can_return_to_first_profile(self):
        lab = self.lab
        first = lab.call("agx_task_start")
        self.assertEqual(first["display_text"], f"Mock response for {RIVER}")
        lab.host = GROVE
        self.assertEqual(lab.call("agx_task_status")["count"], 0)
        second = lab.call("agx_task_start")
        self.assertEqual(second["display_text"], f"Mock response for {GROVE}")
        self.assertNotEqual(first["task_id"], second["task_id"])
        lab.host = RIVER
        self.assertEqual(lab.call("agx_task_status")["count"], 1)
        resumed = lab.call("agx_task_status", task_id=first["task_id"])
        self.assertEqual(resumed["display_text"], first["display_text"])
        self.assertEqual(len(lab.web.calls), 2)

    def test_follow_host_switch_while_first_worker_is_running(self):
        lab = self.lab
        lab.web.hold_owner = RIVER
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(lab.call, "agx_task_start")
            try:
                self.assertTrue(lab.web.started.wait(7), "First request never arrived")
                lab.host = GROVE
                other = lab.call("agx_task_start")
                self.assertEqual(other["display_text"], f"Mock response for {GROVE}")
                self.assertFalse(pending.done())
            finally:
                lab.web.release.set()
            first = pending.result()
        self.assertEqual(first["display_text"], f"Mock response for {RIVER}")
        self.assertEqual(lab.call("agx_task_status")["tasks"][0]["task_id"], other["task_id"])

    def test_parallel_workers_do_not_share_profile(self):
        lab = self.lab
        lab.router = Router(Mode.MANUAL)
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = {k: pool.submit(lab.call, "agx_task_start", manual=k) for k in (RIVER, GROVE)}
            for owner, future in pending.items():
                result = future.result()
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["display_text"], f"Mock response for {owner}")
        self.assertCountEqual([token for _, token in lab.web.calls], [f"fixture-{RIVER}", f"fixture-{GROVE}"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
