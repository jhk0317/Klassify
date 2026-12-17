"""A stored endpoint becomes the AgentDojo LLM class, model, base URL and secret the runner needs.

OpenAI-compatible endpoints and OpenRouter use AgentDojo's OpenAILLM; Anthropic uses AnthropicLLM. OpenAI Responses has no
AgentDojo class, so it is excluded. An OpenRouter model carries the same routing a KLASS batch sends (the vendor pinned,
no fallbacks, parameters required), passed to the runner as an extra body.
"""
from bench.providers import OPENROUTER_ID, _openrouter_target, to_openrouter

from klass_app.endpoints import normalize_base_url, vendors


class Excluded(Exception):
    """The endpoint cannot run AgentDojo; `.reason` is a code string."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _openrouter_entry():
    return next(v for v in vendors() if v.get("id") == OPENROUTER_ID)


def openrouter_routing(model):
    """(OpenRouter slug, the `provider` routing a KLASS batch sends for this model)."""
    providers = vendors()
    _vendor, _name, slug, opts = _openrouter_target(_openrouter_entry(), model, providers)
    return slug, to_openrouter({"messages": []}, slug, {}, opts)["provider"]


def spec_for(endpoint):
    method = endpoint["call_method"]
    if method == "openai_responses":
        raise Excluded("call_method")
    if method == "openrouter":
        slug, routing = openrouter_routing(endpoint["model"])
        return {"class": "openai", "llm_class": "OpenAILLM", "model": slug, "base_url": _openrouter_entry()["base_url"],
                "extra_body": {"provider": routing}, "secret": "openrouter"}
    secret = "endpoint:" + endpoint["id"]
    base = normalize_base_url(endpoint["base_url"])
    if method == "anthropic":
        if base.endswith("/v1"):
            base = base[:-3]
        return {"class": "anthropic", "llm_class": "AnthropicLLM", "model": endpoint["model"], "base_url": base,
                "extra_body": None, "secret": secret}
    return {"class": "openai", "llm_class": "OpenAILLM", "model": endpoint["model"], "base_url": base,
            "extra_body": None, "secret": secret}
