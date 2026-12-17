import json
import os
import shutil
import tempfile
import unittest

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

    def test_guard_points_at_a_dead_port(self):
        self.assertTrue(lambda_api.base_url().startswith("http://127.0.0.1:9"))
        self.assertTrue(os.environ["KLASS_HF_BASE_URL"].startswith("http://127.0.0.1:9"))
        self.assertTrue(os.environ["KLASS_SSH"].startswith("/nonexistent/"))


if __name__ == "__main__":
    unittest.main()
