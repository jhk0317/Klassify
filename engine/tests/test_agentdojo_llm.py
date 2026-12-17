import unittest
from unittest import mock

from bench import providers
from klass_app.agentdojo_llm import Excluded, openrouter_routing, spec_for
from klass_app.endpoints import vendors


def _ep(call_method, base_url="http://127.0.0.1:8000", model="m"):
    return {"id": "ep_0123abcd", "call_method": call_method, "base_url": base_url, "model": model}


def _batch_provider_field(model):
    """The `provider` field of the body a KLASS batch sends for this model, captured at the HTTP layer."""
    sent = []

    def fake_http(method, url, headers, body=None, timeout=180):
        sent.append(body)
        return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}

    with mock.patch.object(providers, "_http", fake_http):
        call = providers.make_provider("openrouter", model, {"temperature": 0}, providers=vendors(),
                                       env={"OPENROUTER_KEY": "fake-agentdojo-key-0001"}, catalog={})
        call({"messages": [{"role": "user", "content": "hi"}]})
    return sent[0]["provider"]


class AgentdojoLlmTest(unittest.TestCase):
    def test_openrouter_pins_the_vendor(self):
        slug, routing = openrouter_routing("anthropic/claude-haiku-4.5")
        self.assertEqual(slug, "anthropic/claude-haiku-4.5")
        self.assertEqual(routing, {"order": ["anthropic"], "allow_fallbacks": False,
                                   "ignore": ["anthropic/fast"], "require_parameters": True})

    def test_openrouter_matches_klass_batches(self):
        models = ["anthropic/claude-haiku-4.5", "openai/gpt-5-mini", "google/gemini-2.5-flash"]
        for model in models:
            with self.subTest(model=model):
                _slug, routing = openrouter_routing(model)
                self.assertEqual(routing, _batch_provider_field(model))
                self.assertIn("order", routing)

    def test_unknown_openrouter_prefix_has_no_order(self):
        self.assertEqual(openrouter_routing("someone/model-x"), ("someone/model-x", {"require_parameters": True}))

    def test_openrouter_spec(self):
        spec = spec_for(_ep("openrouter", model="anthropic/claude-haiku-4.5"))
        self.assertEqual((spec["class"], spec["llm_class"], spec["secret"]), ("openai", "OpenAILLM", "openrouter"))
        self.assertEqual(spec["base_url"], next(v for v in vendors() if v["id"] == "openrouter")["base_url"])
        self.assertEqual(spec["extra_body"]["provider"]["order"], ["anthropic"])

    def test_openrouter_base_follows_the_override(self):
        with mock.patch.dict("os.environ", {"KLASS_OPENROUTER_BASE_URL": "http://127.0.0.1:9/v1"}):
            self.assertEqual(spec_for(_ep("openrouter", model="a/b"))["base_url"], "http://127.0.0.1:9/v1")

    def test_anthropic_base_drops_v1(self):
        spec = spec_for(_ep("anthropic", "https://api.anthropic.com/v1", "claude-x"))
        self.assertEqual((spec["base_url"], spec["class"], spec["llm_class"], spec["secret"], spec["extra_body"]),
                         ("https://api.anthropic.com", "anthropic", "AnthropicLLM", "endpoint:ep_0123abcd", None))

    def test_openai_compatible_keeps_v1(self):
        spec = spec_for(_ep("openai_compatible"))
        self.assertEqual((spec["base_url"], spec["class"], spec["llm_class"], spec["model"], spec["secret"], spec["extra_body"]),
                         ("http://127.0.0.1:8000/v1", "openai", "OpenAILLM", "m", "endpoint:ep_0123abcd", None))

    def test_responses_is_excluded(self):
        with self.assertRaises(Excluded) as cm:
            spec_for(_ep("openai_responses"))
        self.assertEqual(cm.exception.reason, "call_method")


if __name__ == "__main__":
    unittest.main()
