import unittest

from klass_app import endpoints
from klass_app.endpoints import EndpointError, list_models, normalize_base_url, provider_for
from tests.helpers import Engine, FakeOpenAI


def _ep(call_method="openai_compatible", base_url="http://localhost:8000/v1", model="fake-good"):
    return {"id": "ep_0123abcd", "label": model, "call_method": call_method, "base_url": base_url, "model": model}


class EndpointsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = FakeOpenAI()

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()

    def test_normalize_base_url(self):
        for raw in ("http://localhost:8000", "http://localhost:8000/", "http://localhost:8000/v1/", " http://localhost:8000/v1 "):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_base_url(raw), "http://localhost:8000/v1")
        self.assertEqual(normalize_base_url("https://api.example.com/openai/v1"), "https://api.example.com/openai/v1")

    def test_provider_for_keyless_local(self):
        call = provider_for(_ep(base_url=self.fake.base_url), None, None, timeout=30)
        self.assertEqual(call.endpoint_model, "fake-good")
        reply = call({"messages": [{"role": "user", "content": "한 문장으로 인사해 주세요."}], "tools": []})
        self.assertTrue(reply["content"])

    def test_provider_for_responses_drops_temperature(self):
        call = provider_for(_ep("openai_responses", "https://api.openai.com/v1", "gpt-5.6-luna"), "sk-test", None, timeout=30)
        self.assertEqual(call.not_sent, {"temperature": 0})

    def test_openrouter_requires_key(self):
        with self.assertRaises(EndpointError) as cm:
            provider_for(_ep("openrouter", "", "qwen/qwen3.8-27b"), None, None, timeout=30)
        self.assertEqual(str(cm.exception), "openrouter_key_missing")

    def test_list_models_fake_server(self):
        models = list_models("openai_compatible", self.fake.base_url, None, None)
        got = {m["id"]: m["context_length"] for m in models}
        self.assertIn("fake-good", got)
        self.assertEqual(got["fake-good"], 131072)


class ModelsRouteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = FakeOpenAI()
        cls.engine = Engine()

    @classmethod
    def tearDownClass(cls):
        cls.engine.stop()
        cls.fake.stop()

    def test_models_list_route(self):
        status, body, _ = self.engine.call("POST", "/v1/models/list", {"call_method": "openai_compatible",
                                                                       "base_url": self.fake.base_url, "key": ""})
        self.assertEqual(status, 200)
        self.assertIn("fake-brace", [m["id"] for m in body["models"]])


class LambdaUnresolvedTest(unittest.TestCase):
    def test_unresolved_lambda_url_fails_loudly(self):
        ep = {"id": "ep_1", "call_method": "openai_compatible", "base_url": "lambda://0123456789ab", "model": "m"}
        self.assertTrue(endpoints.is_lambda(ep))
        self.assertFalse(endpoints.is_lambda(dict(ep, base_url="http://localhost:8000/v1")))
        with self.assertRaises(endpoints.EndpointError) as cm:
            endpoints.provider_for(ep, "k", None, timeout=5)
        self.assertEqual(str(cm.exception), "lambda_unresolved")
        with self.assertRaises(endpoints.EndpointError) as cm:
            endpoints.list_models("openai_compatible", "lambda://0123456789ab", "k", None)
        self.assertEqual(str(cm.exception), "lambda_unresolved")


if __name__ == "__main__":
    unittest.main()
