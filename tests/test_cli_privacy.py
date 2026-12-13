"""Exercise the source CLI with only synthetic secrets and loopback traffic."""

import contextlib
import http.server
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class PrivacyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        home = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(patch.dict(
            os.environ, AGX_HOME=home, NO_PROXY="127.0.0.1", AGX_PROXY="",
            AGX_ORIGIN="", GEMINI_COOKIE="", CURL_HOME=home,
        ))
        os.environ.pop("AGX_WRITE_SESSION_ENV", None)
        source = Path(__file__).resolve().parents[1] / "src/agx_cli.py"
        spec = importlib.util.spec_from_file_location("privacy_cli", source)
        cls.cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.cli)
        cls.enterClassContext(patch.object(cls.cli, "_load_user_cfg", return_value={}))

    def test_env_export(self):
        with patch.object(self.cli, "write_secret_file") as write:
            if os.name == "nt":
                self.cli.save_env_file({"graphql_xsrf": "dummy"})
                write.assert_not_called()
            with patch.dict(os.environ, AGX_WRITE_SESSION_ENV="1"):
                self.cli.save_env_file({"graphql_xsrf": "dummy"})
                self.assertIn("GEMINI_XSRF=dummy", write.call_args.args[1])

    def test_nonpersistent_sync(self):
        cli = self.cli
        with (
            patch.object(cli, "load_cookie", return_value="SID=dummy"),
            patch.object(cli, "load_state", return_value={}),
            patch.object(cli, "run_curl_request", return_value=(
                "200", "", 'window.WIZ_global_data = {"FdrFJe":"dummy"}',
            )),
            patch.object(cli, "fetch_graphql_xsrf", return_value=("200", "dummy")),
            patch.object(cli, "fetch_available_models", return_value=[]),
            patch.object(cli, "save_env_file") as export,
            patch.object(cli, "save_state") as save,
        ):
            self.assertEqual(cli.perform_sync(persist=False, quiet=True)["f_sid"], "dummy")
            export.assert_not_called()
            save.assert_not_called()

    def test_reports(self):
        state = dict.fromkeys(
            "email gaia_id authuser rpc_prefix f_sid graphql_xsrf api_key server_token snlm0e bl pa_host".split(),
            "private-account-value",
        )
        state.update(synced_at="today", last_conversation={
            "conversationId": "private-chat", "parentRequestId": "private-request",
            "parentResponseId": "private-response",
        })
        for reveal in (False, True):
            with (
                patch.object(self.cli, "load_state", return_value=state),
                patch.object(self.cli, "load_cookie", return_value="SID=dummy"),
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                self.cli.print_sync_report(state, show_secrets=reveal)
                self.cli.cmd_status(SimpleNamespace(verify=False, show_secrets=reveal))
            self.assertEqual("privat" in output.getvalue(), reveal)
            if reveal:
                self.assertIn("private-chat", output.getvalue())
                self.assertIn("private-account-value", output.getvalue())

    def test_curl_errors(self):
        failure = subprocess.CompletedProcess([], 7, b"", b"private-credential")
        with patch.object(subprocess, "run", return_value=failure) as run:
            with self.assertRaises(RuntimeError) as error:
                self.cli.run_curl_request("http://127.0.0.1")
            self.assertEqual(run.call_args.args[0][:2], ["curl", "-q"])
            self.assertEqual(str(error.exception), "curl failed: exit code 7")

    def test_text_transport_without_temp_credentials(self):
        seen = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append((self.headers.get("Cookie"), self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args):
                pass

        payload = '@dummy "quoted"\r\nline\t\U0001f310\\n' * 512
        headers = ["Cookie: SID=dummy"]
        with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/"
                with patch.object(self.cli, "_write_temp_secret_bytes", side_effect=AssertionError):
                    self.cli.run_curl_request(url, method="POST", headers=headers, body=payload)
                    cfg = self.cli._build_curl_config(url, method="POST", headers=headers, body_text=payload)
                    with self.cli._start_curl_stream(cfg) as proc:
                        self.assertNotIn("dummy", repr(proc.args))
                        self.assertEqual(proc.stdout.read(), b"ok")
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(seen, [("SID=dummy", payload.encode())] * 2)

    def test_redirects(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen.append((self.path, self.headers.get("Cookie"), self.headers.get("X-Test")))
                if self.path == "/ok":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"ok")
                else:
                    self.send_response(302)
                    self.send_header("Location", "/ok" if self.path == "/same" else other + "/ok")
                    self.end_headers()

        def serve():
            server = self.enterContext(http.server.HTTPServer(("127.0.0.1", 0), Handler))
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            self.addCleanup(worker.join)
            self.addCleanup(server.shutdown)
            return f"http://127.0.0.1:{server.server_port}"

        base, other = serve(), serve()
        options = dict(headers=["Cookie: SID=dummy", "X-Test: dummy"], follow_redirects=True,
                       with_meta=True, timeout=3)
        self.assertEqual(self.cli.run_curl_request(base + "/same", **options),
                         ("200", base + "/ok", "ok"))
        with self.assertRaisesRegex(RuntimeError, "cross-origin"):
            self.cli.run_curl_request(base + "/different", **options)
        self.assertEqual(seen, [(path, "SID=dummy", "dummy") for path in ("/same", "/ok", "/different")])


if __name__ == "__main__":
    unittest.main()
