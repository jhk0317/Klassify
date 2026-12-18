import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

from tests.helpers import Engine, seed_path

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = Engine()

    @classmethod
    def tearDownClass(cls):
        cls.engine.stop()

    def test_requires_token(self):
        status, body, _ = self.engine.call("GET", "/v1/health", token=None)
        self.assertEqual(status, 401)
        status, body, _ = self.engine.call("GET", "/v1/health", token="wrong")
        self.assertEqual(status, 401)
        self.assertIn("error", body)

    def test_health(self):
        with open(os.path.join(ENGINE, "ENGINE_SOURCE.json"), encoding="utf-8") as f:
            version = json.load(f)["engine_version"]
        status, body, _ = self.engine.call("GET", "/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["ok"], True)
        self.assertEqual(body["engine_version"], version)
        self.assertEqual(body["set"], {"id": "klass-injection", "version": "4.3.1"})
        self.assertEqual(body["data_dir"], self.engine.data_dir)
        self.assertEqual(body["seed_mismatch"], False)

    def test_health_reports_probe_and_python(self):
        import platform
        status, body, _ = self.engine.call("GET", "/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["probe_version"], "probe-1")
        self.assertEqual(body["python"], platform.python_version())

    def test_health_reports_python_path(self):
        status, body, _ = self.engine.call("GET", "/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["python_path"], sys.executable)

    def test_secret_roundtrip_not_exposed(self):
        status, _, _ = self.engine.call("PUT", "/v1/secrets/openrouter", {"value": "sk-or-test"})
        self.assertEqual(status, 204)
        self.assertEqual(self.engine.ctx.secrets.get("openrouter"), "sk-or-test")
        _, _, raw = self.engine.call("GET", "/v1/health")
        self.assertNotIn("sk-or-test", raw)
        status, _, _ = self.engine.call("PUT", "/v1/secrets/openrouter", {"value": None})
        self.assertEqual(status, 204)
        self.assertIsNone(self.engine.ctx.secrets.get("openrouter"))

    def test_secret_name_rejected(self):
        status, body, _ = self.engine.call("PUT", "/v1/secrets/endpoint:..x", {"value": "x"})
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "bad_secret_name"})
        # a name with a slash never reaches the route at all
        self.assertEqual(self.engine.call("PUT", "/v1/secrets/endpoint:../x", {"value": "x"})[0], 404)
        status, _, _ = self.engine.call("PUT", "/v1/secrets/endpoint:ep_0123abcd", {"value": "x"})
        self.assertEqual(status, 204)

    def test_unknown_route_and_method(self):
        self.assertEqual(self.engine.call("GET", "/v1/nope")[0], 404)
        self.assertEqual(self.engine.call("POST", "/v1/health", {})[0], 405)


class ProcessTest(unittest.TestCase):
    def _spawn(self, token=True):
        env = {k: v for k, v in os.environ.items() if k != "KLASS_ENGINE_TOKEN"}
        if token:
            env["KLASS_ENGINE_TOKEN"] = "proc-token"
        return subprocess.Popen([sys.executable, "-m", "klass_app", "--data-dir", tempfile.mkdtemp(prefix="klass-data-"),
                                 "--seed", seed_path()], cwd=ENGINE, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_exits_on_stdin_eof(self):
        p = self._spawn()
        try:
            ready = json.loads(p.stdout.readline())
            self.assertEqual(ready["event"], "ready")
            self.assertIsInstance(ready["port"], int)
            self.assertTrue(ready["engine_version"].startswith("engine-"))
            self.assertEqual(ready["pid"], p.pid)
            p.stdin.close()
            deadline = time.time() + 5
            while p.poll() is None and time.time() < deadline:
                time.sleep(0.05)
            self.assertIsNotNone(p.poll(), "engine still running 5 s after stdin closed")
        finally:
            if p.poll() is None:
                p.kill()
            p.stdout.close()
            p.stderr.close()

    def test_missing_token_exit_code(self):
        p = self._spawn(token=False)
        try:
            self.assertEqual(p.wait(timeout=30), 2)
        finally:
            p.stdin.close()
            p.stdout.close()
            p.stderr.close()



class LocalServerTest(unittest.TestCase):
    def test_binding_never_asks_the_resolver(self):
        import socket
        from http.server import BaseHTTPRequestHandler
        from unittest import mock

        from klass_app.server import LocalServer

        with mock.patch.object(socket, "getfqdn", side_effect=AssertionError("getfqdn called")):
            server = LocalServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        try:
            self.assertEqual(server.server_name, "127.0.0.1")
            self.assertEqual(server.server_port, server.server_address[1])
            self.assertGreater(server.server_port, 0)
        finally:
            server.server_close()

    def test_the_fakes_never_ask_the_resolver(self):
        """The macOS CI runner's resolver holds every getfqdn for seconds, so a fake bound the stdlib way starts late and
        the tests that wait on it time out there only."""
        import socket
        from unittest import mock

        from tests import fake_hf, fake_lambda_api, fake_vllm
        from tests.helpers import FakeOpenAI

        state = os.path.join(tempfile.mkdtemp(), "state.json")  # read per request; none is made here
        with mock.patch.object(socket, "getfqdn", side_effect=AssertionError("getfqdn called")):
            serving = [fake_hf.serve(state)[0], fake_lambda_api.serve(state)[0]]  # these run serve_forever already
            vllm = fake_vllm.serve(state, 0)  # its caller runs serve_forever
            fake = FakeOpenAI()
        fake.stop()
        for server in serving:
            server.shutdown()
            server.server_close()
        vllm.server_close()

    def test_no_server_is_bound_the_stdlib_way(self):
        """Every HTTP server the engine or its tests start is a LocalServer: a new fake made with http.server's own classes
        would bring the runner's resolver wait back."""
        import re

        here = os.path.dirname(os.path.abspath(__file__))
        found = []
        for folder in (here, os.path.join(os.path.dirname(here), "klass_app")):
            for name in sorted(os.listdir(folder)):
                if name.endswith(".py"):
                    with open(os.path.join(folder, name), encoding="utf-8") as f:
                        for n, line in enumerate(f, 1):
                            if re.search(r"\b(?:Threading)?HTTPServer\(\(", line):
                                found.append("%s:%d" % (name, n))
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
