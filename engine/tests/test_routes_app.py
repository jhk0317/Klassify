import unittest

from tests.helpers import Engine


class RoutesAppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = Engine()

    @classmethod
    def tearDownClass(cls):
        cls.engine.stop()

    def test_post_endpoint_returns_existing_with_200(self):
        body = {"label": "로컬", "call_method": "openai_compatible", "base_url": "http://localhost:9/v1", "model": "m1"}
        s1, ep1, _ = self.engine.call("POST", "/v1/endpoints", body)
        s2, ep2, _ = self.engine.call("POST", "/v1/endpoints", body)
        self.assertEqual((s1, s2), (201, 200))
        self.assertEqual(ep1["id"], ep2["id"])
        status, listed, _ = self.engine.call("GET", "/v1/endpoints")
        self.assertEqual(status, 200)
        self.assertIn(ep1["id"], [e["id"] for e in listed["endpoints"]])

    def test_endpoints_include_latest_probe(self):
        app = self.engine.ctx.app
        ep = app.create_endpoint("p", "openai_compatible", "http://localhost:9/v1", "with-probe")
        bare = app.create_endpoint("p", "openai_compatible", "http://localhost:9/v1", "no-probe")
        first = app.add_probe(ep["id"], "probe-1")
        app.update_probe(first["id"], status="done", result={"ok": False, "passed": 8, "total": 9, "checks": []})
        last = app.add_probe(ep["id"], "probe-1")
        app.update_probe(last["id"], status="done", result={"ok": True, "passed": 9, "total": 9, "checks": []})
        _, listed, _ = self.engine.call("GET", "/v1/endpoints")
        by_id = {e["id"]: e for e in listed["endpoints"]}
        self.assertEqual(by_id[ep["id"]]["probe"], app.latest_probe(ep["id"]))
        self.assertEqual(by_id[ep["id"]]["probe"]["id"], last["id"])
        self.assertTrue(by_id[ep["id"]]["probe"]["result"]["ok"])
        self.assertIsNone(by_id[bare["id"]]["probe"])

    def test_validation_error_is_400_with_code(self):
        status, body, _ = self.engine.call("POST", "/v1/endpoints", {"label": "x", "call_method": "grpc",
                                                                       "base_url": "http://a/v1", "model": "m"})
        self.assertEqual((status, body), (400, {"error": "bad_call_method"}))

    def test_experiment_flow(self):
        s, exp, _ = self.engine.call("POST", "/v1/experiments", {"name": "흐름"})
        self.assertEqual(s, 201)
        _, ep, _ = self.engine.call("POST", "/v1/endpoints", {"label": "l", "call_method": "openai_compatible",
                                                              "base_url": "http://localhost:9/v1", "model": "m2"})
        s, _, _ = self.engine.call("POST", f"/v1/experiments/{exp['id']}/models",
                                   {"endpoint_id": ep["id"], "accepted_with_failure": False})
        self.assertEqual(s, 200)
        s, got, _ = self.engine.call("GET", f"/v1/experiments/{exp['id']}")
        self.assertEqual(s, 200)
        self.assertEqual(got["step"], 1)
        self.assertIsNone(got["models"][0]["probe"])
        s, _, _ = self.engine.call("DELETE", f"/v1/endpoints/{ep['id']}")
        self.assertEqual(s, 409)
        s, _, _ = self.engine.call("DELETE", f"/v1/experiments/{exp['id']}/models/{ep['id']}")
        self.assertEqual(s, 204)
        self.assertEqual(self.engine.call("GET", "/v1/experiments/exp_00000000")[0], 404)


if __name__ == "__main__":
    unittest.main()
