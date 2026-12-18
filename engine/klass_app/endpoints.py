"""A user's endpoint (call method, base URL, model) becomes the engine's provider callable; model lists per call method.

Keys come in as plain strings: the routes and probe jobs look them up in Secrets, so this module stays pure.
"""
import json
import os
from urllib.parse import urlparse

from bench.providers import ANTHROPIC_VERSION, _http, make_provider, openrouter_catalog

ADAPTER = {"openai_compatible": "openai_chat", "openai_responses": "openai_responses",
           "anthropic": "anthropic_messages", "openrouter": "openrouter_chat"}
DEFAULT_BASE = {"openai_responses": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com/v1"}
OFFICIAL_PARAMS = {"temperature": 0}
NO_KEY = "no-key"  # local servers started without --api-key accept any bearer value
_VENDORS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "openrouter_vendors.json")


class EndpointError(Exception):
    """A code string the UI turns into words, e.g. openrouter_key_missing."""


def vendors():
    with open(_VENDORS_PATH, encoding="utf-8") as f:
        out = json.load(f)
    override = os.environ.get("KLASS_OPENROUTER_BASE_URL")  # tests and the e2e smoke point OpenRouter at a fake server
    if override:
        out = [dict(v, base_url=override) if v.get("id") == "openrouter" else v for v in out]
    return out


def normalize_base_url(url):
    """Trim spaces and trailing slashes; a bare scheme://host[:port] gets /v1. A URL with a path keeps it (Z.AI's /v4)."""
    url = (url or "").strip().rstrip("/")
    if url and urlparse(url).path in ("", "/"):
        url += "/v1"
    return url


def _default_sampling(call_method):
    want = {"openai_responses": "openai", "anthropic": "anthropic"}.get(call_method)
    entry = next((v for v in vendors() if v.get("id") == want), None) if want else None
    return list((entry or {}).get("default_sampling_models", []))


def is_lambda(endpoint):
    """A Lambda endpoint's URL names its config, not an address; only the Lambda manager can resolve it."""
    return (endpoint.get("base_url") or "").startswith("lambda://")


def provider_for(endpoint, key, openrouter_key, *, timeout):
    if is_lambda(endpoint):
        raise EndpointError("lambda_unresolved")
    method, model = endpoint["call_method"], endpoint["model"]
    if method == "openrouter":
        if not openrouter_key:
            raise EndpointError("openrouter_key_missing")
        return make_provider("openrouter", model, dict(OFFICIAL_PARAMS), providers=vendors(),
                             env={"OPENROUTER_KEY": openrouter_key}, timeout=timeout)
    cfg = {"id": endpoint["id"], "label": endpoint.get("label") or model, "adapter": ADAPTER[method],
           "base_url": normalize_base_url(endpoint["base_url"]), "key_env": ["KLASS_ENDPOINT_KEY"],
           "supported_params": ["temperature", "top_p", "max_tokens", "seed"],
           "default_sampling_models": _default_sampling(method)}
    return make_provider(cfg["id"], model, dict(OFFICIAL_PARAMS), providers=[cfg],
                         env={"KLASS_ENDPOINT_KEY": key or NO_KEY}, timeout=timeout)


def list_models(call_method, base_url, key, openrouter_key):
    """[{"id", "context_length"}] the endpoint offers; context_length is None when the server does not say."""
    if (base_url or "").startswith("lambda://"):
        raise EndpointError("lambda_unresolved")
    if call_method == "openrouter":
        catalog = openrouter_catalog(providers=vendors(), env={"OPENROUTER_KEY": openrouter_key or ""})
        return sorted(({"id": m["id"], "context_length": m.get("context_length")} for m in catalog.values()
                       if "tools" in (m.get("supported_parameters") or [])), key=lambda m: m["id"])
    base = normalize_base_url(base_url or DEFAULT_BASE.get(call_method, ""))
    if call_method == "anthropic":
        headers = {"x-api-key": key or "", "anthropic-version": ANTHROPIC_VERSION}
    else:
        headers = {"Authorization": "Bearer " + (key or NO_KEY)}
    resp = _http("GET", base + "/models", headers, timeout=15) or {}
    out = []
    for m in resp.get("data") or []:
        if isinstance(m, dict) and m.get("id"):
            out.append({"id": m["id"], "context_length": m.get("max_model_len") or m.get("context_length")})
    return sorted(out, key=lambda m: m["id"])
