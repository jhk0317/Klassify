"""The Hugging Face pre-check: decides, before anything is billed, whether a repository can be served and on which GPUs.

check() reads the repository's metadata and a few small files, never the weights. The HF token goes out only in the
Authorization header, and only for a private or gated repository (or after an anonymous 401 or 404); a redirect to
another host drops it. Nothing here logs or returns the token.
"""
from __future__ import annotations

import fnmatch
import http.client
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

DEFAULT_BASE = "https://huggingface.co"
DOWNLOAD_EXCLUDE = ("*.bin", "*.pt", "*.pth", "*.gguf", "*.onnx", "*.msgpack", "*.h5", "*.ot", "*.tflite",
                    "original/*")
UTILIZATION = 0.90
CONCURRENT = 4
FIT_CONTEXT_CAP = 32768
OVERHEAD_MIN = 2 * 2**30
OVERHEAD_SHARE = 0.10
GIB = 2**30


def base_url() -> str:
    return os.environ.get("KLASS_HF_BASE_URL") or DEFAULT_BASE


class CheckError(Exception):
    """code: not_found | unreachable."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """Follows a redirect but never carries the Authorization header to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            new.headers = {k: v for k, v in new.headers.items() if k.lower() != "authorization"}
            new.unredirected_hdrs = {k: v for k, v in new.unredirected_hdrs.items() if k.lower() != "authorization"}
        return new


def _ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return None


def _get(path: str, token: Optional[str], timeout: float = 25.0):
    """Returns (status, body bytes). A network failure is CheckError("unreachable")."""
    url = base_url().rstrip("/") + path
    req = urllib.request.Request(url, method="GET")
    req.add_header("Accept", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    handlers = [_SameHostRedirect()]
    if url.startswith("https"):
        ctx = _ssl_context()
        if ctx is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read()
        except (OSError, http.client.HTTPException):
            return e.code, b""
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
        raise CheckError("unreachable", "Hugging Face에 연결할 수 없습니다.") from e


def _json(raw: bytes):
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError as e:
        raise CheckError("unreachable", "Hugging Face의 응답을 읽을 수 없습니다.") from e
    return data if isinstance(data, dict) else {}


def kv_bytes_per_token(layers: int, kv_heads: int, head_dim: int) -> int:
    return 2 * layers * kv_heads * head_dim * 2


def pick_parser(template: Optional[str], model_type: Optional[str], repo: str):
    """(tool-call parser, reasoning parser) for vLLM; the first rule that matches wins."""
    t = template or ""
    mt = model_type or ""
    if "<function=" in t:
        return "qwen3_xml", None
    if "<tool_call>" in t:
        if mt in ("qwen3", "qwen3_moe"):
            return "hermes", "qwen3"
        return "hermes", ("deepseek_r1" if "<think>" in t else None)
    if mt == "llama4":
        return "llama4_pythonic", None
    if "<|python_tag|>" in t or ("Environment: ipython" in t and mt == "llama"):
        return "llama3_json", None
    if "[TOOL_CALLS]" in t:
        return "mistral", None
    if mt == "gpt_oss":
        return "openai", "openai_gptoss"
    if mt == "glm4_moe":
        return ("glm47" if re.search(r"GLM-4\.7", repo) else "glm45"), None
    if mt == "deepseek_v3":
        parser = "deepseek_v31" if "<｜tool▁calls▁begin｜>" in t and "<｜tool▁sep｜>" in t else "deepseek_v3"
        return parser, ("deepseek_r1" if re.search(r"R1", repo) else None)
    if mt.startswith("granite") or "granite" in repo.lower():
        return ("granite4" if mt.startswith("granitemoehybrid") or re.search(r"granite-4", repo, re.I)
                else "granite"), None
    return None, None


def _template_text(tokenizer_config) -> Optional[str]:
    tpl = (tokenizer_config or {}).get("chat_template")
    if isinstance(tpl, str):
        return tpl
    if isinstance(tpl, list):
        by_name = {e.get("name"): e.get("template") for e in tpl if isinstance(e, dict)}
        for name in ("tool_use", "default"):
            if isinstance(by_name.get(name), str):
                return by_name[name]
    return None


def _first(config: dict, *keys):
    """The first key present, from text_config when there is one, then from the top level."""
    for source in (config.get("text_config"), config):
        if isinstance(source, dict):
            for k in keys:
                if source.get(k) is not None:
                    return source[k]
    return None


# The keys vLLM reads a model's maximum length from (R-P4-18); with max_target_positions, it takes the smallest.
MAX_CONTEXT_KEYS = ("max_position_embeddings", "n_positions", "max_seq_len", "seq_length", "model_max_length",
                    "max_sequence_length", "max_seq_length", "seq_len")


def _length(value) -> Optional[int]:
    """A positive whole number of tokens (an int, or a float with no fraction); None for anything else."""
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if isinstance(value, int) and value > 0 else None


def max_context_of(config: dict) -> Optional[int]:
    """The longest context vLLM derives for the model (R-P4-18a): the smallest positive whole number among
    MAX_CONTEXT_KEYS and max_target_positions, read from text_config when the config has one (vLLM's hf_text_config),
    else from the top level. rope_scaling is not applied. None when no key holds such a number."""
    text = config.get("text_config")
    source = text if isinstance(text, dict) else config
    lengths = [_length(source.get(k)) for k in MAX_CONTEXT_KEYS + ("max_target_positions",)]
    lengths = [n for n in lengths if n is not None]
    return min(lengths) if lengths else None


def check(repo: str, token: Optional[str], *, min_context: int) -> dict:
    quoted = urllib.parse.quote(repo, safe="/")
    api_path = "/api/models/" + quoted + "?blobs=true"
    status, raw = _get(api_path, None)
    sent_token = None
    if status in (401, 404):
        if not token:
            if status == 404:
                raise CheckError("not_found", "저장소를 찾을 수 없습니다.")
            return _empty(repo, min_context, ["token_needed"], private=True)
        status, raw = _get(api_path, token)
        sent_token = token
        if status in (401, 403):
            return _empty(repo, min_context, ["token_rejected"], private=True)
    if status == 404:
        raise CheckError("not_found", "저장소를 찾을 수 없습니다.")
    if status != 200:
        raise CheckError("unreachable", "Hugging Face가 응답하지 않습니다.")
    info = _json(raw)
    sha = info.get("sha") or ""
    private = bool(info.get("private"))
    gated = info.get("gated") or False
    blocks: list = []
    if (private or gated) and sent_token is None:
        sent_token = token
    needs_token = (private or gated) and not token

    files = [{"name": s.get("rfilename"), "size": int(s.get("size") or (s.get("lfs") or {}).get("size") or 0)}
             for s in info.get("siblings") or [] if s.get("rfilename")]
    weights = [f for f in files if f["name"].endswith(".safetensors")]
    if not weights:
        blocks.append("no_safetensors")
    result = _empty(repo, min_context, blocks, private=private)
    result.update(sha=sha, short_sha=sha[:7], gated=gated, license=_license(info), files=files,
                  weights_bytes=sum(f["size"] for f in weights), safetensors_files=len(weights),
                  download_bytes=sum(f["size"] for f in files
                                     if not any(fnmatch.fnmatch(f["name"], p) for p in DOWNLOAD_EXCLUDE)),
                  params=dict((info.get("safetensors") or {}).get("parameters") or {}))

    if needs_token:
        blocks.append("token_needed")
        return result
    resolve = "/" + quoted + "/resolve/" + sha + "/"
    status, raw = _get(resolve + "config.json", sent_token)
    if status in (401, 403):
        blocks.append("token_rejected")
        if gated:
            blocks.append("gated_license")
        return result
    if status == 404:
        # No config.json at this revision (an adapter-only repository): vLLM can never serve it, so it is a block.
        blocks.append("no_config")
        return result
    if status != 200:
        raise CheckError("unreachable", "Hugging Face가 응답하지 않습니다.")
    config = _json(raw)
    template = _template_text(((info.get("config") or {}).get("tokenizer_config")))
    if template is None:
        status, raw = _get(resolve + "chat_template.jinja", sent_token)
        if status == 200:
            template = raw.decode("utf-8", "replace")
    names = {f["name"] for f in files}
    generation = {}
    if "generation_config.json" in names:
        status, raw = _get(resolve + "generation_config.json", sent_token)
        if status == 200:
            generation = _json(raw)

    model_type = config.get("model_type") or (info.get("config") or {}).get("model_type")
    heads = _first(config, "num_attention_heads")
    layers = _first(config, "num_hidden_layers")
    kv_heads = _first(config, "num_key_value_heads") or heads
    head_dim = _first(config, "head_dim")
    if head_dim is None and heads and _first(config, "hidden_size"):
        head_dim = _first(config, "hidden_size") // heads
    max_context = max_context_of(config)
    quant = (config.get("quantization_config") or {}).get("quant_method")
    parser, reasoning = pick_parser(template, model_type, repo)
    tools = bool(template and "tools" in template)
    if config.get("auto_map"):
        blocks.append("remote_code")
    if max_context is None:
        blocks.append("no_max_context")  # vLLM would fall back to 2048 tokens
    elif max_context < min_context:
        blocks.append("context_too_short")
    if None in (layers, heads, kv_heads, head_dim):
        blocks.append("unknown_shape")
    warnings = []
    if not tools:
        warnings.append("template_no_tools")
    if parser is None:
        warnings.append("no_parser")
    if quant:
        warnings.append("quantized")
    result.update(
        architectures=config.get("architectures") or [], model_type=model_type, max_context=max_context,
        layers=layers, kv_heads=kv_heads, head_dim=head_dim, attention_heads=heads,
        kv_bytes_per_token=(kv_bytes_per_token(layers, kv_heads, head_dim)
                            if layers and kv_heads and head_dim else None),
        dtype="auto" if quant or "F16" in result["params"] else "bfloat16", quantization=quant,
        tools_in_template=tools, parser=parser, reasoning_parser=reasoning, generation_defaults=generation,
        warnings=warnings)
    return result


def _license(info: dict) -> Optional[str]:
    lic = (info.get("cardData") or {}).get("license")
    if lic:
        return lic
    for tag in info.get("tags") or []:
        if isinstance(tag, str) and tag.startswith("license:"):
            return tag[len("license:"):]
    return None


def _empty(repo: str, min_context: int, blocks: list, *, private: bool) -> dict:
    return {"repo": repo, "sha": None, "short_sha": None, "private": private, "gated": False, "license": None,
            "files": [], "weights_bytes": 0, "download_bytes": 0, "safetensors_files": 0, "params": {},
            "dtype": None, "quantization": None, "architectures": [], "model_type": None, "max_context": None,
            "layers": None, "kv_heads": None, "head_dim": None, "attention_heads": None,
            "kv_bytes_per_token": None, "tools_in_template": False, "parser": None, "reasoning_parser": None,
            "generation_defaults": {}, "blocks": blocks, "warnings": [], "min_context": min_context}


def _kv(model: dict, tokens: int) -> int:
    return int(model["kv_bytes_per_token"] or 0) * tokens


def _overhead(weights: int) -> int:
    return int(max(OVERHEAD_MIN, OVERHEAD_SHARE * weights))


def _count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def fit(model: dict, gpu: dict, *, context: int) -> dict:
    """Whether the model's bf16 weights, a KV cache for CONCURRENT runs at once and some overhead fit the GPUs. A type
    whose GPU count or memory is not known (a description lambda_api could not read) never fits: unknown_memory."""
    if not _count(gpu.get("gpus")) or not _count(gpu.get("gpu_memory_gb")):
        return {"verdict": "no", "why": "unknown_memory", "need_bytes": None, "have_bytes": None}
    have = int(gpu["gpus"] * gpu["gpu_memory_gb"] * GIB * UTILIZATION)
    w = int(model["weights_bytes"])
    need = w + _kv(model, max(context, CONCURRENT * min(context, FIT_CONTEXT_CAP))) + _overhead(w)  # vLLM must hold one full max_model_len
    tight = w + _kv(model, context) + _overhead(w)
    out = {"verdict": "no", "why": None, "need_bytes": need, "have_bytes": have}
    if model.get("kv_bytes_per_token") is None or model.get("attention_heads") is None:
        out["why"] = "unknown_shape"
        return out
    if not gpu.get("bf16", True):
        out["why"] = "no_bf16"
        return out
    heads, kv_heads, n = model.get("attention_heads"), model.get("kv_heads"), gpu["gpus"]
    if n > 1 and "kv_heads" in model and kv_heads is None:  # a stored endpoint from before kv_heads: the split is unknown
        out["why"] = "unknown_shape"
        return out
    if n > 1 and ((heads and heads % n) or (kv_heads and kv_heads % n and n % kv_heads)):
        out["why"] = "heads_split"
        return out
    if need <= have:
        out["verdict"] = "fits"
    elif tight <= have:
        out["verdict"] = "tight"
        out["need_bytes"] = tight
    else:
        out["why"] = "too_big"
    return out


def default_choice(model: dict, types: list, *, context: int):
    """The cheapest bf16 type the model fits on that has a region, with its first region; None when there is none. A
    type without a price is never the default: its cost could not be shown."""
    priced = [t for t in types if t.get("price_cents_per_hour") is not None]
    for t in sorted(priced, key=lambda x: (x["price_cents_per_hour"], x.get("name") or "")):
        if t.get("regions") and fit(model, t, context=context)["verdict"] == "fits":
            return t["name"], t["regions"][0]
    return None


def prep_seconds(weights_bytes: int) -> int:
    return round(300 + 180 + weights_bytes / 200e6 + 180)
