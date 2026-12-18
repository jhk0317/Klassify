import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

from klass_app import lambda_api
from klass_app.lambda_api import LambdaClient, LambdaError
from tests import fake_lambda_api

KEY = "fake-lambda-key-0001"


class FakeClock:
    def __init__(self):
        self.now = 100.0
        self.slept = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.slept.append(s)
        self.now += s


class LambdaApiTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="klass-lambda-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.state = os.path.join(self.dir, "state.json")
        self.calls = os.path.join(self.dir, "calls.jsonl")
        fake_lambda_api.edit(self.state, lambda s: s.update(calls_file=self.calls))
        self.server, self.base = fake_lambda_api.serve(self.state)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.t = FakeClock()
        self.client = self._client()

    def _client(self, key=KEY, base=None):
        return LambdaClient(key, base=base or self.base, sleep=self.t.sleep, clock=self.t.clock)

    def _calls(self):
        with open(self.calls) as f:
            return [json.loads(l) for l in f if l.strip()]

    def _launch(self, c=None):
        return (c or self.client).launch(region="us-west-1", instance_type="gpu_1x_a6000", ssh_key_name="klassify",
                                         name="klassify-1", tags={"klassify": "1", "run": "r1"}, user_data="#cloud-config")

    def test_types_are_normalized(self):
        types = {t["name"]: t for t in self.client.instance_types()}
        a = types["gpu_1x_a6000"]
        self.assertEqual((a["gpu"], a["gpu_memory_gb"], a["bf16"], a["arch"], a["price_cents_per_hour"], a["regions"]),
                         ("A6000", 48, True, "x86_64", 109, ["us-west-1"]))
        self.assertFalse(types["gpu_1x_rtx6000"]["bf16"])
        self.assertEqual(types["gpu_1x_gh200"]["arch"], "arm64")
        self.assertEqual(types["gpu_8x_a100"]["gpus"], 8)
        prices = [t["price_cents_per_hour"] for t in self.client.instance_types()]
        self.assertEqual(prices, sorted(prices))

    def test_memory_from_description_or_fallback(self):
        self.assertEqual(lambda_api.gpu_memory_gb("A10 (24 GB PCIe)"), 24)
        self.assertEqual(lambda_api.gpu_memory_gb("NVIDIA A6000"), 48)
        self.assertEqual(lambda_api.gpu_memory_gb("NVIDIA A100"), 40)

    def test_launch_payload(self):
        iid = self._launch()
        self.assertTrue(iid)
        body = [c for c in self._calls() if c["path"] == "/instance-operations/launch"][0]["body"]
        self.assertEqual(body["region_name"], "us-west-1")
        self.assertEqual(body["instance_type_name"], "gpu_1x_a6000")
        self.assertEqual(body["ssh_key_names"], ["klassify"])
        self.assertEqual(body["image"]["family"], "lambda-stack-24-04")
        self.assertEqual(body["tags"], [{"key": "klassify", "value": "1"}, {"key": "run", "value": "r1"}])
        self.assertEqual((body["name"], body["user_data"]), ("klassify-1", "#cloud-config"))
        calls = self._calls()
        self.assertTrue(all(c["auth"] == "Bearer " + KEY for c in calls))
        self.assertTrue(all(KEY not in json.dumps(c["body"]) for c in calls))

    def test_instance_never_carries_jupyter_fields(self):
        iid = self._launch()
        for inst in (self.client.instance(iid), self.client.instances()[0]):
            self.assertEqual(inst["id"], iid)
            self.assertEqual(inst["status"], "active")
            self.assertEqual(inst["tags"], {"klassify": "1", "run": "r1"})
            self.assertEqual(inst["region"], "us-west-1")
            self.assertNotIn("jupyter", json.dumps(inst))
        self.assertIsNone(self.client.instance("nope"))
        self.client.terminate([iid])
        self.assertEqual(self.client.instances(), [])

    def test_sends_a_user_agent_of_its_own(self):
        self.client.instance_types()
        agent = self._calls()[-1]["agent"]
        self.assertTrue(agent)
        self.assertFalse(agent.startswith("Python-urllib"))
        self.assertEqual(agent, lambda_api.USER_AGENT)

    def test_a_cloudflare_403_is_blocked_not_a_bad_key(self):
        with mock.patch.object(lambda_api, "USER_AGENT", "Python-urllib/3.9"):
            with self.assertRaises(LambdaError) as cm:
                self.client.instance_types()
        self.assertEqual((cm.exception.code, cm.exception.status), ("blocked", 403))

    def test_a_401_and_an_api_403_are_a_rejected_key(self):
        with self.assertRaises(LambdaError) as cm:
            self._client(key="fake-lambda-key-9999").instance_types()
        self.assertEqual((cm.exception.code, cm.exception.status), ("key_rejected", 401))
        self.assertEqual(lambda_api._code_for(403, "global/invalid-api-key"), "key_rejected")
        self.assertEqual(lambda_api._code_for(403, ""), "blocked")
        self.assertEqual(lambda_api._code_for(401, ""), "key_rejected")

    def test_errors_map_to_codes(self):
        with self.assertRaises(LambdaError) as cm:
            self._client(key="fake-lambda-key-9999").instance_types()
        self.assertEqual(cm.exception.code, "key_rejected")
        fake_lambda_api.edit(self.state, lambda s: s.update(launch_error="capacity"))
        with self.assertRaises(LambdaError) as cm:
            self._launch()
        self.assertEqual(cm.exception.code, "no_capacity")
        fake_lambda_api.edit(self.state, lambda s: s.update(launch_error="quota"))
        with self.assertRaises(LambdaError) as cm:
            self._launch()
        self.assertEqual(cm.exception.code, "quota")
        with self.assertRaises(LambdaError) as cm:
            self._client(base="http://127.0.0.1:9/api/v1").instance_types()
        self.assertEqual(cm.exception.code, "unreachable")

    def test_rate_limit_waits_then_succeeds(self):
        fake_lambda_api.edit(self.state, lambda s: s.update(rate_limit_next=2))
        self.assertTrue(self.client.instance_types())
        self.assertEqual(self.t.slept, [2, 4])

    def test_rate_limit_gives_up(self):
        fake_lambda_api.edit(self.state, lambda s: s.update(rate_limit_next=99))
        with self.assertRaises(LambdaError) as cm:
            self.client.instance_types()
        self.assertEqual(cm.exception.code, "rate_limited")
        self.assertEqual(self.t.slept, [2, 4, 8, 16, 30])

    def test_requests_are_paced(self):
        for _ in range(3):
            self.client.instance_types()
        self.assertEqual(self.t.slept, [1.0, 1.0])
        self.t.slept.clear()
        self._launch()
        t0 = self.t.now
        self._launch()
        self.assertAlmostEqual(self.t.now - t0, 12.0 + 0.0, delta=0.01)
        self.assertLessEqual(max(self.t.slept), 12.0)

    def test_ensure_ssh_key_replaces_a_different_key(self):
        self.client.ensure_ssh_key("klassify", "ssh-ed25519 AAAA one")
        self.client.ensure_ssh_key("klassify", "ssh-ed25519 AAAA one")
        keys = lambda: fake_lambda_api.edit(self.state, lambda s: list(s["ssh_keys"]))
        self.assertEqual([k["public_key"] for k in keys()], ["ssh-ed25519 AAAA one"])
        self.client.ensure_ssh_key("klassify", "ssh-ed25519 BBBB two")
        self.assertEqual([k["public_key"] for k in keys()], ["ssh-ed25519 BBBB two"])
        methods = [c["method"] for c in self._calls() if c["path"].startswith("/ssh-keys") and c["method"] != "GET"]
        self.assertEqual(methods, ["POST", "DELETE", "POST"])

    def test_edit_replaces_the_state_file_whole(self):  # M8: a reader (the e2e's, the delay's) never sees half of it
        with open(self.state, encoding="utf-8") as reader:
            fake_lambda_api.edit(self.state, lambda s: s.update(next_id=99))
            self.assertEqual(json.load(reader)["next_id"], 1)  # the file it opened was replaced, not rewritten under it
        with open(self.state, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["next_id"], 99)
        self.assertEqual(sorted(n for n in os.listdir(self.dir) if n.startswith("state.json")),
                         ["state.json", "state.json.lock"])  # no temporary file left behind

    def test_a_fresh_state_does_not_leak_into_the_defaults(self):
        import copy
        before = copy.deepcopy(fake_lambda_api.DEFAULT_STATE)
        servers = []
        for n in (1, 2):
            path = os.path.join(self.dir, "fresh%d.json" % n)
            server, base = fake_lambda_api.serve(path)
            servers.append(server)
            c = self._client(base=base)
            if n == 1:
                self._launch(c)
                c.ensure_ssh_key("klassify", "ssh-ed25519 AAAA one")
                self.assertEqual(len(c.instances()), 1)
            else:
                self.assertEqual(c.instances(), [])
                self.assertEqual(fake_lambda_api.edit(path, lambda s: s["ssh_keys"]), [])
        for server in servers:
            server.shutdown()
            server.server_close()
        self.assertEqual(fake_lambda_api.DEFAULT_STATE, before)

    def test_an_instance_carries_its_type_and_price(self):
        iid = self._launch()
        for inst in (self.client.instance(iid), self.client.instances()[0]):
            self.assertEqual((inst["instance_type"], inst["gpu"], inst["price_cents_per_hour"]), ("gpu_1x_a6000", "A6000", 109))

    def test_pacing_holds_concurrent_requests_apart(self):
        # R-P4-5 item 10: workers, the monitor and terminate() share one client; two threads must not both pass the gap
        gate, inside, slept = threading.Event(), threading.Event(), []
        now = [100.0]

        def sleep(s):
            slept.append(s)
            if len(slept) == 1:
                inside.set()
                gate.wait(5)
            now[0] += s
        c = LambdaClient(KEY, base=self.base, sleep=sleep, clock=lambda: now[0])
        c._last_request = now[0]  # the next request must wait MIN_GAP
        first = threading.Thread(target=c._pace, args=(False,))
        first.start()
        self.assertTrue(inside.wait(5))
        second = threading.Thread(target=c._pace, args=(False,))
        second.start()
        time.sleep(0.2)
        self.assertTrue(second.is_alive())  # waiting its turn, not pacing from the same old timestamp
        gate.set()
        first.join(5)
        second.join(5)
        self.assertEqual(slept, [1.0, 1.0])
        self.assertEqual(now[0], 102.0)

    def test_a_rate_limited_launch_paces_the_launch_gap_once(self):
        self._launch()
        fake_lambda_api.edit(self.state, lambda s: s.update(rate_limit_next=2))
        self.t.slept.clear()
        self._launch()
        self.assertEqual(self.t.slept, [12.0, 2, 4])

    def test_a_broken_response_is_unreachable(self):
        # http.client errors that are not OSError (IncompleteRead) must not escape raw into the monitor thread
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)

        def answer():
            conn, _ = listener.accept()
            with conn:
                conn.recv(65536)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{\"data\"")
        threading.Thread(target=answer, daemon=True).start()
        c = self._client(base="http://127.0.0.1:%d/api/v1" % listener.getsockname()[1])
        with self.assertRaises(LambdaError) as cm:
            c.instance_types()
        self.assertEqual(cm.exception.code, "unreachable")

    def test_guard_points_at_a_dead_port(self):
        self.assertTrue(lambda_api.base_url().startswith("http://127.0.0.1:9"))
        self.assertTrue(os.environ["KLASS_HF_BASE_URL"].startswith("http://127.0.0.1:9"))
        self.assertTrue(os.environ["KLASS_SSH"].startswith("/nonexistent/"))


if __name__ == "__main__":
    unittest.main()
