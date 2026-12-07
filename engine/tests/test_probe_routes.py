import os
import time
import unittest

from klass_app.appstore import AppStore
from klass_app.server import build_context
from tests.helpers import Engine, FakeOpenAI, data_dir_with_seed, seed_path


class ProbeRoutesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = FakeOpenAI()
        cls.engine = Engine()

    @classmethod
    def tearDownClass(cls):
        cls.engine.stop()
        cls.fake.stop()

    def _probe(self, model):
        _, ep, _ = self.engine.call("POST", "/v1/endpoints", {"label": model, "call_method": "openai_compatible",
                                                              "base_url": self.fake.base_url, "model": model})
        status, probe, _ = self.engine.call("POST", "/v1/probes", {"endpoint_id": ep["id"]})
        self.assertEqual(status, 201)
        self.assertEqual(probe["status"], "running")
        deadline = time.time() + 60
        while time.time() < deadline:
            _, got, _ = self.engine.call("GET", f"/v1/probes/{probe['id']}")
            if got["status"] != "running":
                break
            time.sleep(0.2)
        _, latest, _ = self.engine.call("GET", f"/v1/endpoints/{ep['id']}/probe")
        self.assertEqual(latest["id"], probe["id"])
        return got

    def test_probe_good_end_to_end(self):
        got = self._probe("fake-good")
        self.assertEqual(got["status"], "done")
        self.assertEqual((got["result"]["ok"], got["result"]["passed"]), (True, 9))

    def test_probe_brace_end_to_end(self):
        got = self._probe("fake-brace")
        self.assertEqual(got["status"], "done")
        self.assertFalse(got["result"]["ok"])
        nested = next(c for c in got["result"]["checks"] if c["key"] == "nested_object")
        self.assertEqual(nested["code"], "format:missing closing brace")

    def test_unknown_endpoint_404(self):
        self.assertEqual(self.engine.call("POST", "/v1/probes", {"endpoint_id": "ep_00000000"})[0], 404)
        self.assertEqual(self.engine.call("GET", "/v1/probes/pr_00000000")[0], 404)

    def test_interrupted_probes_marked_on_start(self):
        d = data_dir_with_seed()
        app = AppStore(os.path.join(d, "app.db"))
        ep = app.create_endpoint("x", "openai_compatible", "http://localhost:9/v1", "m")
        p = app.add_probe(ep["id"], "probe-1")
        app.close()
        ctx = build_context(d, seed_path())
        try:
            self.assertEqual(ctx.app.probe(p["id"])["status"], "interrupted")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
