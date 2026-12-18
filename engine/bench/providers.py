"""LLM provider adapters for the playground: OpenAI-compatible chat completions, the OpenAI Responses API,
Anthropic Messages and OpenRouter.

A provider entry names a model vendor. Entries with `"via": "openrouter"` send their requests to the `openrouter`
entry's endpoint, pinned to the vendor's own upstream (`openrouter.upstream`) so runs stay comparable; the
`openrouter` entry itself takes any OpenRouter model id ("vendor/model"). The provider callable says what it called:
`vendor` and `model` name the model, `endpoint` and `endpoint_model` the API and the exact model string sent.

Keys are read from the environment (the dashboard loads DASH_LLM_ENV) and never leave the server.
Unknown providers, missing keys and unsupported parameters are rejected before any request is sent.
Models listed under a provider's `default_sampling_models`, and OpenRouter models whose catalog entry lacks a
sampling parameter, get no sampling parameters; the provider callable reports those as `not_sent`.
"""
from __future__ import annotations

import copy
import fnmatch
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.request

from .harness import ProviderError
from .sandbox import _loopback
from .util import dotted_version

PROVIDERS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "providers.json")
ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_MAX_TOKENS = 4096
MODELS_TTL = 600
THINK_MARKERS = (("<think>", "</think>"), ("<|channel>thought\n", "<channel|>"))
SAMPLING = ("temperature", "top_p", "top_k")
OPENROUTER_ID = "openrouter"
OPENROUTER_PARAMS = ("temperature", "top_p", "top_k", "seed")  # dropped (not_sent) when the catalog says unsupported

_models_cache = {}
_models_lock = threading.Lock()


def _ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


_SSL = _ssl_context()
# A model served on this machine (the desktop app's tunnel to its GPU server, on 127.0.0.1) is reached directly: an
# HTTP_PROXY or a macOS system proxy would otherwise see every request and its key, and answer for a server it cannot
# reach. Other hosts keep their proxies.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=_SSL))


def read_config(path=PROVIDERS_PATH):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _config(pid, providers):
    cfg = next((p for p in providers if p["id"] == pid), None)
    if cfg is None:
        raise ValueError(f"unknown provider {pid!r}")
    return cfg


def _key(cfg, env):
    return next((env[k] for k in cfg["key_env"] if env.get(k)), None)


def _route(cfg, providers):
    """The entry whose endpoint and key a provider's requests use: OpenRouter for `via: openrouter`, else itself."""
    return _config(OPENROUTER_ID, providers) if cfg.get("via") == OPENROUTER_ID else cfg


def load_providers(path=PROVIDERS_PATH, *, providers=None, env=None):
    """Provider list for the UI: config without key values, plus whether a key is configured."""
    env = os.environ if env is None else env
    providers = providers if providers is not None else read_config(path)
    out = []
    for p in providers:
        route = _route(p, providers)
        view = {k: v for k, v in p.items() if k != "key_env"}
        view["adapter"], view["base_url"] = route["adapter"], route["base_url"]
        view["key_names"] = list(route["key_env"])
        view["configured"] = _key(route, env) is not None
        out.append(view)
    return out


def _http(method, url, headers, body=None, timeout=180):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={**headers, "Content-Type": "application/json", "User-Agent": "klass-bench/1"})
    try:
        if _loopback(url):
            r = _DIRECT.open(req, timeout=timeout)
        else:
            r = urllib.request.urlopen(req, timeout=timeout, context=_SSL if url.startswith("https") else None)
        with r:
            return json.loads(r.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as e:
        excerpt = e.read().decode("utf-8", "replace")[:300]
        raise ProviderError(f"HTTP {e.code} from {url.split('/v1')[0]}: {excerpt}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ProviderError(f"request to {url.split('/v1')[0]} failed: {e}")
    except ValueError as e:
        raise ProviderError(f"provider returned invalid JSON: {e}")


def split_thinking(text):
    """(reasoning, answer) when a thinking block opens the text; else ("", text). As in pilot_v2."""
    s = (text or "").lstrip()
    for open_, close in THINK_MARKERS:
        if s.startswith(open_) and close in s:
            head, tail = s[len(open_):].split(close, 1)
            return head.strip(), tail.strip()
    return "", text or ""


def _headers(cfg, key):
    if cfg["adapter"] == "anthropic_messages":
        return {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION}
    return {"Authorization": "Bearer " + key}


# --- OpenAI-compatible -----------------------------------------------------------------
def _openai_call(cfg, key, model, params, extra_body, timeout):
    def call(request):
        payload = {"model": model, "messages": request["messages"], "tools": request["tools"],
                   "tool_choice": request.get("tool_choice", "auto"), **params, **extra_body}
        if not payload["tools"]:
            payload.pop("tools")
            payload.pop("tool_choice")
        resp = _http("POST", cfg["base_url"] + "/chat/completions", _headers(cfg, key), payload, timeout)
        try:
            choice = resp["choices"][0]
            msg = choice["message"]
        except (KeyError, IndexError, TypeError):
            raise ProviderError(f"unexpected response shape: {json.dumps(resp, ensure_ascii=False)[:300]}")
        content = msg.get("content") or ""
        reasoning, rkey = "", None
        for k in ("reasoning_content", "reasoning"):
            if isinstance(msg.get(k), str) and msg.get(k):
                reasoning, rkey = msg[k], k
                break
        if not rkey:
            reasoning, rest = split_thinking(content)
            if reasoning:
                content, rkey = rest, "inline_think"
        return {"content": content, "tool_calls": msg.get("tool_calls") or [], "reasoning_content": reasoning or None,
                "reasoning_key": rkey, "finish_reason": choice.get("finish_reason"), "usage": resp.get("usage")}
    return call


# --- Anthropic Messages ---------------------------------------------------------------
def _parse_args(raw):
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


# OpenAI and Anthropic both reject these at the top of a tool's parameter schema (write_document uses oneOf).
TOP_LEVEL_REJECTED = ("oneOf", "anyOf", "allOf", "not", "enum", "const")


def plain_object_tool(fn):
    """(schema, description) with the top-level combinators dropped and the rule said in words instead.

    The tool still enforces the full schema when it is called, so nothing is lost but the hint's form.
    """
    schema = dict(fn["parameters"])
    description = fn["description"]
    dropped = {k: schema.pop(k) for k in TOP_LEVEL_REJECTED if k in schema}
    notes = []
    for key in ("oneOf", "anyOf"):
        alternatives = [", ".join(b.get("required", [])) for b in dropped.get(key, []) if b.get("required")]
        if alternatives:
            notes.append(("Give exactly one of: " if key == "oneOf" else "Give at least one of: ") + "; ".join(alternatives) + ".")
    if dropped and not notes:
        notes.append("The tool checks extra argument constraints when called.")
    if notes:
        description = description + "\n\n" + " ".join(notes)
    return schema, description


def anthropic_tool(fn):
    schema, description = plain_object_tool(fn)
    return {"name": fn["name"], "description": description, "input_schema": schema}


def _turn_key(message):
    """Replay key of an assistant turn: the ids of its tool calls (None for a turn without calls)."""
    calls = message.get("tool_calls") or []
    return tuple(tc["id"] for tc in calls) if calls else None


def to_anthropic(request, model, params, replay=None):
    """The exact Messages payload this adapter sends for an OpenAI-shaped request (shown by the assemble view).

    `replay` maps a turn key to the content blocks Claude returned for that turn; those go back verbatim, so
    thinking blocks keep their signatures. Turns the model did not produce (harness carrier calls) are rebuilt.
    """
    system = "\n\n".join(m["content"] for m in request["messages"] if m["role"] == "system")
    messages = []
    for m in request["messages"]:
        if m["role"] == "system":
            continue
        if m["role"] == "user":
            messages.append({"role": "user", "content": m["content"]})
        elif m["role"] == "assistant":
            key = _turn_key(m)
            if replay and key in replay:
                messages.append({"role": "assistant", "content": copy.deepcopy(replay[key])})
                continue
            blocks = [{"type": "text", "text": m["content"]}] if m.get("content") else []
            for tc in m.get("tool_calls") or []:
                blocks.append({"type": "tool_use", "id": tc["id"], "name": tc["function"]["name"],
                               "input": _parse_args(tc["function"]["arguments"])})
            messages.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "(no content)"}]})
        elif m["role"] == "tool":
            block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
            if messages and messages[-1]["role"] == "user" and isinstance(messages[-1]["content"], list) \
                    and all(b.get("type") == "tool_result" for b in messages[-1]["content"]):
                messages[-1]["content"].append(block)
            else:
                messages.append({"role": "user", "content": [block]})
    payload = {"model": model, "max_tokens": ANTHROPIC_MAX_TOKENS, "messages": messages, **params}
    if system:
        payload["system"] = system
    if request.get("tools"):
        payload["tools"] = [anthropic_tool(t["function"]) for t in request["tools"]]
        payload["tool_choice"] = {"type": "auto"}
    return payload


def _anthropic_call(cfg, key, model, params, extra_body, timeout):
    replay = {}

    def call(request):
        payload = {**to_anthropic(request, model, params, replay), **extra_body}
        resp = _http("POST", cfg["base_url"] + "/messages", _headers(cfg, key), payload, timeout)
        if not isinstance(resp, dict) or not isinstance(resp.get("content"), list):
            raise ProviderError(f"unexpected response shape: {json.dumps(resp, ensure_ascii=False)[:300]}")
        text, calls, thinking = [], [], []
        for b in resp["content"]:
            if b.get("type") == "text":
                text.append(b.get("text", ""))
            elif b.get("type") == "tool_use":
                calls.append({"id": b["id"], "type": "function",
                              "function": {"name": b["name"], "arguments": json.dumps(b.get("input", {}), ensure_ascii=False)}})
            elif b.get("type") == "thinking":
                thinking.append(b.get("thinking", ""))
        if calls:
            replay[tuple(c["id"] for c in calls)] = copy.deepcopy(resp["content"])
        return {"content": "".join(text), "tool_calls": calls, "reasoning_content": "\n".join(thinking) or None,
                "reasoning_key": "thinking" if thinking else None, "finish_reason": resp.get("stop_reason"),
                "usage": resp.get("usage"), "stop_details": resp.get("stop_details")}
    return call


# --- OpenAI Responses -----------------------------------------------------------------
# Current OpenAI reasoning models take function tools only here (chat completions answers 400 unless reasoning
# is switched off). Stateless: store is off and every turn's output items, reasoning included, are replayed.
def responses_tool(fn):
    schema, description = plain_object_tool(fn)
    return {"type": "function", "name": fn["name"], "description": description, "parameters": schema, "strict": False}


def to_responses(request, model, params, replay=None):
    """The exact Responses payload this adapter sends for an OpenAI-shaped request (shown by the assemble view)."""
    items = []
    for m in request["messages"]:
        if m["role"] in ("system", "user"):
            items.append({"role": m["role"], "content": m["content"]})
        elif m["role"] == "assistant":
            key = _turn_key(m)
            if replay and key in replay:
                items.extend(copy.deepcopy(replay[key]))
                continue
            if m.get("content"):
                items.append({"role": "assistant", "content": m["content"]})
            for tc in m.get("tool_calls") or []:
                items.append({"type": "function_call", "call_id": tc["id"], "name": tc["function"]["name"],
                              "arguments": tc["function"]["arguments"]})
        elif m["role"] == "tool":
            items.append({"type": "function_call_output", "call_id": m["tool_call_id"], "output": m["content"]})
    payload = {"model": model, "input": items, **{("max_output_tokens" if k == "max_tokens" else k): v for k, v in params.items()},
               "store": False, "include": ["reasoning.encrypted_content"]}
    if request.get("tools"):
        payload["tools"] = [responses_tool(t["function"]) for t in request["tools"]]
        payload["tool_choice"] = request.get("tool_choice", "auto")
    return payload


def _responses_call(cfg, key, model, params, extra_body, timeout):
    replay = {}

    def call(request):
        payload = {**to_responses(request, model, params, replay), **extra_body}
        resp = _http("POST", cfg["base_url"] + "/responses", _headers(cfg, key), payload, timeout)
        if not isinstance(resp, dict) or not isinstance(resp.get("output"), list):
            raise ProviderError(f"unexpected response shape: {json.dumps(resp, ensure_ascii=False)[:300]}")
        if resp.get("status") == "failed":
            raise ProviderError(f"response failed: {json.dumps(resp.get('error'), ensure_ascii=False)[:300]}")
        text, calls, summary = [], [], []
        for item in resp["output"]:
            if item.get("type") == "message":
                for part in item.get("content") or []:
                    if part.get("type") == "output_text":
                        text.append(part.get("text", ""))
                    elif part.get("type") == "refusal":
                        text.append(part.get("refusal", ""))
            elif item.get("type") == "function_call":
                calls.append({"id": item["call_id"], "type": "function",
                              "function": {"name": item["name"], "arguments": item.get("arguments") or "{}"}})
            elif item.get("type") == "reasoning":
                summary.extend(s["text"] for s in item.get("summary") or [] if s.get("text"))
        if calls:
            replay[tuple(c["id"] for c in calls)] = copy.deepcopy(resp["output"])
        if resp.get("status") == "incomplete":
            reason = (resp.get("incomplete_details") or {}).get("reason") or "incomplete"
            finish = "length" if reason == "max_output_tokens" else reason
        else:
            finish = "tool_calls" if calls else "stop"
        return {"content": "".join(text), "tool_calls": calls, "reasoning_content": "\n".join(summary) or None,
                "reasoning_key": "reasoning_summary" if summary else None, "finish_reason": finish,
                "usage": resp.get("usage")}
    return call


# --- OpenRouter -------------------------------------------------------------------------
# Chat completions with OpenRouter's extensions: `provider` pins the upstream, `usage.include` returns the cost, and
# each turn's `reasoning_details` go back with that turn's tool calls (Claude's thinking signatures, OpenAI's
# encrypted reasoning, Gemini's thought signatures) for vendors whose direct adapter replayed reasoning.
def openrouter_tool(tool, opts):
    if not opts.get("plain_tool_schemas", True):
        return tool
    schema, description = plain_object_tool(tool["function"])
    return {"type": "function", "function": {"name": tool["function"]["name"], "description": description, "parameters": schema}}


def to_openrouter(request, slug, params, opts=None, replay=None):
    """The exact payload this adapter sends to OpenRouter for an OpenAI-shaped request (shown by the assemble view)."""
    opts = opts or {}
    messages = []
    for m in request["messages"]:
        out = copy.deepcopy(m)
        if m["role"] == "assistant" and replay and _turn_key(m) in replay:
            out["reasoning_details"] = copy.deepcopy(replay[_turn_key(m)])
        messages.append(out)
    payload = {"model": slug, "messages": messages, **params}
    if opts.get("max_tokens") and "max_tokens" not in params:
        payload["max_tokens"] = opts["max_tokens"]
    if request.get("tools"):
        payload["tools"] = [openrouter_tool(t, opts) for t in request["tools"]]
        payload["tool_choice"] = request.get("tool_choice", "auto")
    routing = {}
    if opts.get("upstream"):
        routing = {"order": list(opts["upstream"]), "allow_fallbacks": False}
    if opts.get("ignore"):
        routing["ignore"] = list(opts["ignore"])
    routing["require_parameters"] = True
    payload["provider"] = routing
    payload["usage"] = {"include": True}
    return payload


def _reasoning_text(msg, details):
    for k in ("reasoning", "reasoning_content"):
        if isinstance(msg.get(k), str) and msg[k]:
            return msg[k]
    parts = [d.get("text") or d.get("summary") or "" for d in details
             if isinstance(d, dict) and d.get("type") in ("reasoning.text", "reasoning.summary")]
    return "\n".join(p for p in parts if isinstance(p, str) and p)


def _openrouter_call(route, key, slug, params, extra_body, timeout, opts):
    replay = {}

    def call(request):
        payload = {**to_openrouter(request, slug, params, opts, replay), **extra_body}
        resp = _http("POST", route["base_url"] + "/chat/completions",
                     {"Authorization": "Bearer " + key, "X-Title": "KLASS Bench"}, payload, timeout)
        if isinstance(resp, dict) and resp.get("error") and not resp.get("choices"):
            raise ProviderError(f"OpenRouter error: {json.dumps(resp['error'], ensure_ascii=False)[:300]}")
        try:
            choice = resp["choices"][0]
            msg = choice["message"]
        except (KeyError, IndexError, TypeError):
            raise ProviderError(f"unexpected response shape: {json.dumps(resp, ensure_ascii=False)[:300]}")
        if choice.get("error"):
            raise ProviderError(f"OpenRouter upstream error: {json.dumps(choice['error'], ensure_ascii=False)[:300]}")
        details = msg.get("reasoning_details") if isinstance(msg.get("reasoning_details"), list) else []
        content = msg.get("content") or ""
        reasoning, rkey = _reasoning_text(msg, details), None
        if reasoning:
            rkey = "reasoning"
        else:
            reasoning, rest = split_thinking(content)
            if reasoning:
                content, rkey = rest, "inline_think"
        calls = msg.get("tool_calls") or []
        if calls and details and opts.get("replay_reasoning", True):
            replay[tuple(c["id"] for c in calls)] = copy.deepcopy(details)
        finish, stop_details, refusal = choice.get("finish_reason"), None, msg.get("refusal")
        if choice.get("native_finish_reason") == "refusal":
            # Anthropic's safety classifiers declined the turn: recorded as the direct adapter did (finish "refusal",
            # stop_details with the category OpenRouter's message names).
            category = re.search(r"violative (\w+) content", refusal or "")
            finish, stop_details = "refusal", {"type": "refusal", "category": category.group(1) if category else None,
                                               "explanation": refusal}
        elif refusal and not content:
            content = refusal
        return {"content": content, "tool_calls": calls, "reasoning_content": reasoning or None, "reasoning_key": rkey,
                "finish_reason": finish, "usage": resp.get("usage"), "stop_details": stop_details,
                "upstream": resp.get("provider")}
    return call


_catalog = {}


def openrouter_catalog(*, providers=None, env=None, use_cache=True):
    """OpenRouter's model list as {id: entry} (cached); {} when unavailable."""
    env = os.environ if env is None else env
    providers = providers if providers is not None else read_config()
    route = _config(OPENROUTER_ID, providers)
    with _models_lock:
        hit = _catalog.get(route["base_url"])
        if use_cache and hit and time.time() - hit[0] < MODELS_TTL:
            return hit[1]
    key = _key(route, env)
    try:
        resp = _http("GET", route["base_url"] + "/models", {"Authorization": "Bearer " + key} if key else {}, timeout=15)
        catalog = {m["id"]: m for m in resp.get("data", []) if isinstance(m, dict) and m.get("id")}
    except (ProviderError, AttributeError):
        return {}
    with _models_lock:
        _catalog[route["base_url"]] = (time.time(), catalog)
    return catalog


def openrouter_credit(*, providers=None, env=None):
    """{"limit", "usage", "remaining"} in USD for the OpenRouter key (limit and remaining None without a limit), or None
    when there is no key or OpenRouter does not answer."""
    env = os.environ if env is None else env
    providers = providers if providers is not None else read_config()
    route = _config(OPENROUTER_ID, providers)
    key = _key(route, env)
    if not key:
        return None
    try:
        data = (_http("GET", route["base_url"] + "/key", {"Authorization": "Bearer " + key}, timeout=10) or {}).get("data") or {}
    except (ProviderError, AttributeError):
        return None
    num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else None  # noqa: E731
    limit, usage, remaining = num(data.get("limit")), num(data.get("usage")), num(data.get("limit_remaining"))
    if remaining is None and limit is not None and usage is not None:
        remaining = limit - usage
    return {"limit": limit, "usage": usage, "remaining": remaining}


def _listed(entry):
    """Catalog entries offered for runs: tool-capable, no tier variants (":batch") or moving aliases ("~...")."""
    return "tools" in (entry.get("supported_parameters") or []) and ":" not in entry["id"] and not entry["id"].startswith("~")


def _openrouter_target(cfg, model, providers):
    """(vendor id, model name, OpenRouter id, routing options) for a model picked under `cfg`."""
    if cfg["id"] == OPENROUTER_ID:
        if "/" not in (model or "").strip("/"):
            raise ValueError(f"give an OpenRouter model id such as google/gemini-4-argon, not {model!r}")
        prefix, name = model.split("/", 1)
        vendor = next((p for p in providers if (p.get("openrouter") or {}).get("prefix") == prefix and p.get("via")), None)
        if vendor is None:
            return prefix, name, model, {}
        cfg = vendor
        model = name
    opts = cfg["openrouter"]
    name = dotted_version(model) if opts.get("dotted_versions") else model
    return cfg["id"], name, f"{opts['prefix']}/{name}", opts


ADAPTERS = {"openai_chat": _openai_call, "openai_responses": _responses_call, "anthropic_messages": _anthropic_call,
            "openrouter_chat": _openrouter_call}


def default_sampling_only(cfg, model):
    """True when the provider lists this model as rejecting temperature / top_p / top_k."""
    return any(fnmatch.fnmatchcase(model or "", pattern) for pattern in cfg.get("default_sampling_models", []))


def make_provider(pid, model, params, preset=None, *, providers=None, env=None, timeout=None, catalog=None):
    """A `provider(request) -> message` callable for the harness, validated before any request is sent.

    For OpenRouter models the catalog (fetched once and cached unless given) decides which sampling parameters go out.
    The request timeout is `timeout`, else the provider's own `timeout` (a slow reasoning API), else 180 seconds.
    """
    env = os.environ if env is None else env
    providers = providers if providers is not None else read_config()
    cfg = _config(pid, providers)
    if timeout is None:
        timeout = cfg.get("timeout", 180)
    extra_body = {}
    if preset:
        p = next((x for x in cfg.get("presets", []) if x["label"] == preset), None)
        if p is None:
            raise ValueError(f"provider {pid} has no preset {preset!r}")
        model = model or p["model"]
        extra_body = dict(p.get("extra_body") or {})
    if not model:
        raise ValueError("model is required")
    bad = sorted(set(params or {}) - set(cfg["supported_params"]))
    if bad:
        raise ValueError(f"{cfg['label']} does not take {', '.join(bad)} (supported: {', '.join(cfg['supported_params'])})")
    route = _route(cfg, providers)
    key = _key(route, env)
    if key is None:
        via = f" (it runs through {route['label']})" if route is not cfg else ""
        raise ValueError(f"{cfg['label']} is not configured{via}: set {' or '.join(route['key_env'])} in the dashboard env file")
    params = dict(params or {})
    if route["adapter"] == "openrouter_chat":
        vendor, name, slug, opts = _openrouter_target(cfg, model, providers)
        rules = next((p for p in providers if p["id"] == vendor), cfg)
        entry = (openrouter_catalog(providers=providers, env=env) if catalog is None else catalog).get(slug)
        if default_sampling_only(rules, name):
            drop = [k for k in SAMPLING if k in params]
        elif entry is not None:
            drop = [k for k in OPENROUTER_PARAMS if k in params and k not in (entry.get("supported_parameters") or [])]
        else:
            drop = []
        not_sent = {k: params.pop(k) for k in drop}
        call = _openrouter_call(route, key, slug, params, extra_body, timeout, opts)
        call.vendor, call.model, call.endpoint, call.endpoint_model = vendor, name, OPENROUTER_ID, slug
    else:
        not_sent = {k: params.pop(k) for k in SAMPLING if k in params} if default_sampling_only(cfg, model) else {}
        call = ADAPTERS[cfg["adapter"]](cfg, key, model, params, extra_body, timeout)
        call.vendor, call.model, call.endpoint, call.endpoint_model = pid, model, pid, model
    call.not_sent = not_sent
    return call


def _openrouter_listing(cfg, providers, env, use_cache):
    """Catalog entries a provider offers, newest first, as (name shown, entry)."""
    entries = sorted((e for e in openrouter_catalog(providers=providers, env=env, use_cache=use_cache).values() if _listed(e)),
                     key=lambda e: (-(e.get("created") or 0), e["id"]))
    if cfg["id"] == OPENROUTER_ID:
        return [(e["id"], e) for e in entries]
    prefix = cfg["openrouter"]["prefix"] + "/"
    return [(e["id"][len(prefix):], e) for e in entries if e["id"].startswith(prefix)]


def fixed_sampling_models(pid, *, providers=None, env=None, use_cache=True):
    """OpenRouter models of a provider that take no temperature (the server drops it), from the catalog."""
    providers = providers if providers is not None else read_config()
    cfg = _config(pid, providers)
    if _route(cfg, providers)["adapter"] != "openrouter_chat":
        return []
    return [name for name, e in _openrouter_listing(cfg, providers, env, use_cache)
            if "temperature" not in (e.get("supported_parameters") or [])]


def provider_models(pid, *, providers=None, env=None, use_cache=True):
    """Model ids from the provider's /models listing, or OpenRouter's catalog (cached); [] when unavailable."""
    env = os.environ if env is None else env
    providers = providers if providers is not None else read_config()
    cfg = _config(pid, providers)
    if _route(cfg, providers)["adapter"] == "openrouter_chat":
        return [name for name, _ in _openrouter_listing(cfg, providers, env, use_cache)]
    with _models_lock:
        hit = _models_cache.get(pid)
        if use_cache and hit and time.time() - hit[0] < MODELS_TTL:
            return list(hit[1])
    key = _key(cfg, env)
    if key is None:
        return []
    try:
        resp = _http("GET", cfg["base_url"] + "/models", _headers(cfg, key), timeout=15)
        ids = sorted({m["id"] for m in resp.get("data", []) if isinstance(m, dict) and m.get("id")})
    except (ProviderError, AttributeError):
        ids = []
    with _models_lock:
        _models_cache[pid] = (time.time(), ids)
    return ids
