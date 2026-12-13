"""Offline AGX routing lab. Only synthetic profiles and loopback traffic."""
import json
import os
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from routing import Blocked, Mode, Profile, Router

ENTRY = Path(__file__).resolve().parents[2] / "src" / "agx_cli.py"
# Deliberately reversed. Account identity and Google session order are independent.
FIXTURES = {"sample-river": "1", "sample-grove": "0"}
RIVER, GROVE = FIXTURES


class MockWeb(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.endswith("/graphql/xsrfToken"):
            body = "offline"
        elif self.path in ("/agent", "/u/1/agent"):
            slot = "1" if self.path.startswith("/u/1/") else "0"
            owner = self.server.accounts[slot]
            body = "window.WIZ_global_data = " + json.dumps({
                "QrtxK": slot, "S06Grb": owner,
                "oPEP7c": owner.removeprefix("sample-") + "@example.invalid",
                "eptZe": f"/u/{slot}/_/BardChatUi",
            })
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        if "/data/batchexecute" in self.path:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"[]")
            return
        token = self.headers.get("X-Framework-XSRF-Token", "")
        self.server.calls.append((self.path, token))
        for owner, slot in FIXTURES.items():
            if token == f"fixture-{owner}" and self.path.startswith(f"/u/{slot}/_/BardChatUi/"):
                break
        else:
            self.send_error(403)
            return
        if owner == self.server.hold_owner:
            self.server.started.set()
            if not self.server.release.wait(8):
                self.send_error(504)
                return
        turn = {"modelResponses": [{"markdownResponse": f"Mock response for {owner}"}]}
        frame = {"phase": "COMPLETED", "turn": turn}
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps([{"data": {"generate": frame}}]).encode())


@contextmanager
def sandbox():
    with TemporaryDirectory(prefix="agx-routing-") as tmp, ThreadingHTTPServer(
        ("127.0.0.1", 0), MockWeb
    ) as web:
        web.calls = []
        web.accounts = {slot: owner for owner, slot in FIXTURES.items()}
        web.hold_owner = None
        web.started = threading.Event()
        web.release = threading.Event()
        thread = threading.Thread(target=web.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield Lab(Path(tmp), web)
        finally:
            web.release.set()
            web.shutdown()
            thread.join()


class Lab:
    def __init__(self, root, web):
        self.web = web
        self.root = root
        (root / "profiles").mkdir()
        self.homes = {}
        self.exhausted = set()
        self.host = ""
        self.router = Router()
        for owner, slot in FIXTURES.items():
            home = root / "profiles" / owner
            home.mkdir()
            self.homes[owner] = home
            state = {
                "logged_in": True, "synced_at": "offline-fixture",
                "gaia_id": owner, "email": owner.removeprefix("sample-") + "@example.invalid",
                "authuser": slot, "rpc_prefix": f"/u/{slot}/_/BardChatUi",
                "graphql_xsrf": f"fixture-{owner}",
            }
            (home / "session_state.json").write_text(json.dumps(state), encoding="utf-8")
        self.empty = root / "signed-out"
        self.empty.mkdir()

    def profiles(self):
        for owner, home in self.homes.items():
            try:
                state = json.loads((home / "session_state.json").read_text("utf-8"))
            except (OSError, ValueError):
                state = {}
            if not isinstance(state, dict):
                state = {}
            slot = state.get("authuser")
            valid = (
                state.get("logged_in") is True and state.get("gaia_id") == owner
                and slot == FIXTURES[owner] and state.get("rpc_prefix") == f"/u/{slot}/_/BardChatUi"
                and state.get("graphql_xsrf") == f"fixture-{owner}"
            )
            yield Profile(owner, slot, valid, owner in self.exhausted)

    def select(self, manual=""):
        return self.router.select(self.profiles(), host=self.host, manual=manual)

    def _run(self, home, command, request=""):
        # Do not inherit AGX settings, cookies, user home, curl config or proxies.
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "PATH", "COMSPEC") if k in os.environ}
        for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "CURL_HOME", "AGX_HOME",
                    "TEMP", "TMP", "TMPDIR", "XDG_CONFIG_HOME"):
            env[key] = str(home)
        env.update(AGX_ORIGIN=f"http://127.0.0.1:{self.web.server_port}",
                   NO_PROXY="127.0.0.1", ALL_PROXY="http://127.0.0.1:1")
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(ENTRY), command],
            input=request, capture_output=True, encoding="utf-8", cwd=home, env=env, timeout=20, check=True,
        )
        return result.stdout

    def status(self, *, empty=False, manual=""):
        home = self.empty if empty else self.homes[self.select(manual).owner]
        return self._run(home, "status")

    def call(self, name, *, manual="", **arguments):
        # Resolve once before dispatch. The MCP worker inherits this task's private AGX_HOME.
        profile = self.select(manual)
        if name not in {"agx_auth_status", "agx_mcp_model", "agx_task_start", "agx_task_status"}:
            raise Blocked("Unsupported lab method.")
        if name == "agx_task_start":
            arguments = {"prompt": "Offline fixture", "transport": "http", "wait_seconds": 10}
        elif name == "agx_auth_status":
            arguments = {"verify": False}
        elif name == "agx_mcp_model":
            arguments = {"session_key": "same-host-chat", **{
                k: v for k, v in arguments.items() if k in ("relay_enabled", "model")
            }}
        else:
            arguments = {"task_id": arguments.get("task_id", "")}
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": name, "arguments": arguments}}
        reply = json.loads(self._run(self.homes[profile.owner], "mcp-serve", json.dumps(req) + "\n"))
        result = reply["result"]
        if result.get("isError"):
            raise RuntimeError(result["content"][0]["text"])
        return result["structuredContent"]


def demo():
    print("OFFLINE DEMO | Mock Desktop identity and mock Gemini Web")
    with sandbox() as lab:
        for line in lab.status(empty=True).splitlines():
            if "Session cache" in line:
                print(line)
        for owner in (RIVER, GROVE, RIVER):
            lab.host = owner
            print(f"\nSimulated Desktop account = {owner}")
            print(next(line for line in lab.status().splitlines() if "Account:" in line))
            print(lab.call("agx_task_start")["display_text"])
        lab.exhausted.add(RIVER)
        try:
            lab.call("agx_task_start")
        except Blocked as error:
            print(f"\nPaused | {error}")
        lab.exhausted.clear()
        lab.router = Router(Mode.INDEPENDENT, GROVE)
        print(f"Independent | Desktop {lab.host} | AGX {lab.select().owner}")
        lab.router = Router(Mode.MANUAL)
        print(f"Manual | Selected {lab.select(manual=RIVER).owner}")


if __name__ == "__main__":
    demo()
