"""A fake Hugging Face Hub for tests: serve(state_path) in a thread, or python -m tests.fake_hf --state P --port 0
(prints {"port": N}). The state file (optional) may set calls_file: one JSON line {"path", "auth"} per request.

Routes: GET /api/models/{repo}?blobs=true, GET /{repo}/resolve/{sha}/{file}. A repo with "token" in its fixture needs
that bearer token for everything (401 without a valid one); a gated repo answers its metadata to anyone but its files
only to the valid token (401 for a wrong one, 403 for none).
"""
from __future__ import annotations

import argparse
import copy
import json
import threading
from http.server import BaseHTTPRequestHandler
from klass_app.server import LocalServer

TOKEN = "fake-hf-token-0001"
_TOOL_QWEN = "{% if tools %}<tools>{{ tools }}</tools>{% endif %}<tool_call>{{ call }}</tool_call>"
_PLAIN = "{% for m in messages %}{{ m.content }}{% endfor %}"


def _repo(sha, layers, kv_heads, head_dim, heads, weights, *, model_type="qwen2", template=_TOOL_QWEN, context=32768,
          files=None, params=None, extra_config=None, gated=False, token=None, jinja=False, generation=None,
          license="apache-2.0", hidden=None, no_config=False, config_status=None, drop=()):
    config = {"architectures": ["Fake"], "model_type": model_type, "max_position_embeddings": context,
              "num_hidden_layers": layers, "num_key_value_heads": kv_heads, "num_attention_heads": heads,
              "head_dim": head_dim, "hidden_size": hidden or heads * head_dim}
    if context is None:
        del config["max_position_embeddings"]
    config.update(extra_config or {})
    for k in drop:
        config.pop(k, None)
    if files is None:
        files = {"model.safetensors": weights, "config.json": 700, "tokenizer_config.json": 9000}
        if generation is not None:
            files["generation_config.json"] = 200
        if jinja:
            files["chat_template.jinja"] = len(template or "")
    return {"sha": sha, "config": config, "template": template, "jinja": jinja, "files": files,
            "params": params if params is not None else {"BF16": weights // 2}, "gated": gated, "token": token,
            "license": license, "generation": generation, "no_config": no_config,
            "config_status": config_status}


FIXTURES = {
    "Qwen/Qwen2.5-0.5B-Instruct": _repo("a8b602d9dafd3a75d382e62757d83d89fca3be54", 24, 2, 64, 14, 988097824,
                                        generation={"temperature": 0.7, "top_p": 0.8}),
    "Qwen/Qwen2.5-1.5B-Instruct": _repo("989aa7980e4cf806f80c7fef2b1adb7bc71aa306", 28, 2, 128, 12, 3087467144,
                                        generation={"temperature": 0.7, "top_p": 0.8, "top_k": 20}),
    "Qwen/Qwen2.5-7B-Instruct": _repo("a09a35458c702b33eeacc393d103063234e8bc28", 28, 4, 128, 28, 15231233024),
    "Qwen/Qwen3-4B": _repo("1cfa9a7208912126459214e8b04321603b3df60c", 36, 8, 128, 32, 8044982080,
                           model_type="qwen3", template=_TOOL_QWEN + "<think>"),
    "Qwen/Qwen3-Coder-30B-A3B-Instruct": _repo("b2cff646eb4bb1d68355c01b18ae02e7cf42d120", 48, 4, 128, 32,
                                               61000000000, model_type="qwen3_moe",
                                               template="<function={{ name }}>" + _TOOL_QWEN, jinja=True),
    "meta-llama/Llama-3.1-8B-Instruct": _repo("0e9e39f249a16976918f6564b8830bc894c89659", 32, 8, 128, 32,
                                              16060522496, model_type="llama", gated="manual", token=TOKEN,
                                              template="<|python_tag|>{{ tools }}", license="llama3.1"),
    "mistralai/Mistral-7B-Instruct-v0.3": _repo("0d4b76e1efeb5eb6f6b5e757c79870472e04bd3a", 32, 8, 128, 32,
                                                14496078848, model_type="mistral",
                                                template="[TOOL_CALLS]{{ tools }}"),
    "google/gemma-2-2b-it": _repo("299a8560bedf22ed1c72a8a11e7dce4a7f9f51f8", 26, 4, 256, 8, 5228683120,
                                  model_type="gemma2", template=_PLAIN, license="gemma"),
    "test/pickle-only": _repo("1111111111111111111111111111111111111111", 12, 2, 64, 8, 0,
                              files={"pytorch_model.bin": 500000000, "config.json": 700}),
    "test/remote-code": _repo("2222222222222222222222222222222222222222", 12, 2, 64, 8, 400000000,
                              extra_config={"auto_map": {"AutoModel": "modeling.Fake"}}),
    "test/short-context": _repo("3333333333333333333333333333333333333333", 12, 2, 64, 8, 400000000, context=8192),
    "test/private": _repo("4444444444444444444444444444444444444444", 12, 2, 64, 8, 400000000, token=TOKEN),
    "test/awq": _repo("5555555555555555555555555555555555555555", 12, 2, 64, 8, 400000000,
                      extra_config={"quantization_config": {"quant_method": "awq"}},
                      params={"I32": 50000000, "F16": 100000000}),
    "test/adapter-only": _repo("7777777777777777777777777777777777777777", 12, 2, 64, 8, 400000000,
                               files={"adapter_model.safetensors": 400000000, "adapter_config.json": 300},
                               no_config=True),
    "test/config-500": _repo("8888888888888888888888888888888888888888", 12, 2, 64, 8, 400000000,
                             config_status=500),
    "test/n-positions": _repo("5555555555555555555555555555555555555555", 12, 2, 64, 8, 400000000, context=None,
                              extra_config={"n_positions": 8192}),
    "test/no-max-context": _repo("6666666666666666666666666666666666666666", 12, 2, 64, 8, 400000000, context=None),
    "test/string-context": _repo("6767676767676767676767676767676767676767", 12, 2, 64, 8, 400000000, context="8192"),
    "test/float-context": _repo("6868686868686868686868686868686868686868", 12, 2, 64, 8, 400000000, context=8192.0),
    "test/two-lengths": _repo("6969696969696969696969696969696969696969", 12, 2, 64, 8, 400000000, context=131072,
                              extra_config={"max_target_positions": 4096}),
    "test/no-layers": _repo("9999999999999999999999999999999999999999", 12, 2, 64, 8, 400000000,
                            drop=("num_hidden_layers",)),
    "test/no-kv-heads": _repo("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", 12, 2, 64, 8, 400000000,
                              drop=("num_key_value_heads",)),
    "test/mixed-files": _repo("6666666666666666666666666666666666666666", 12, 2, 64, 8, 400000000,
                              files={"model.safetensors": 400000000, "pytorch_model.bin": 800000000,
                                     "original/consolidated.pth": 800000000, "config.json": 700}),
}


def _bearer(headers):
    auth = headers.get("Authorization", "")
    return auth, (auth[len("Bearer "):] if auth.startswith("Bearer ") else None)


def make_handler(state_path):
    fixtures = copy.deepcopy(FIXTURES)

    def calls_file():
        try:
            with open(state_path, encoding="utf-8") as f:
                return json.load(f).get("calls_file")
        except (OSError, ValueError):
            return None

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, status, payload, raw=None):
            out = raw if raw is not None else json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/plain" if raw is not None else "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def do_GET(self):
            path = self.path.split("?")[0]
            auth, token = _bearer(self.headers)
            cf = calls_file()
            if cf:
                with open(cf, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"path": path, "auth": auth}) + "\n")
            if path.startswith("/api/models/"):
                repo = path[len("/api/models/"):]
                fix = fixtures.get(repo)
                if not fix:
                    return self._send(404, {"error": "Repository not found"})
                if fix["token"] and not fix["gated"] and token != fix["token"]:
                    return self._send(401, {"error": "Invalid username or password."})
                siblings = [{"rfilename": n, "size": s} for n, s in fix["files"].items()]
                config = {"architectures": fix["config"]["architectures"], "model_type": fix["config"]["model_type"]}
                if fix["template"] and not fix["jinja"]:
                    config["tokenizer_config"] = {"chat_template": fix["template"]}
                body = {"id": repo, "sha": fix["sha"], "private": bool(fix["token"] and not fix["gated"]),
                        "gated": fix["gated"], "cardData": {"license": fix["license"]}, "siblings": siblings,
                        "config": config, "safetensors": {"parameters": fix["params"]}}
                return self._send(200, body)
            parts = path.strip("/").split("/")
            if len(parts) >= 5 and parts[2] == "resolve":
                repo, name = "/".join(parts[:2]), "/".join(parts[4:])
                fix = fixtures.get(repo)
                if not fix or parts[3] != fix["sha"]:
                    return self._send(404, {"error": "Entry not found"})
                if fix["token"] and token != fix["token"]:
                    return self._send(401 if token else 403, {"error": "Access denied"})
                if name == "config.json":
                    if fix["config_status"]:
                        return self._send(fix["config_status"], {"error": "Server error"})
                    if fix["no_config"]:
                        return self._send(404, {"error": "Entry not found"})
                    return self._send(200, fix["config"])
                if name == "chat_template.jinja" and fix["jinja"]:
                    return self._send(200, None, (fix["template"] or "").encode("utf-8"))
                if name == "generation_config.json" and fix["generation"] is not None:
                    return self._send(200, fix["generation"])
            return self._send(404, {"error": "Entry not found"})

    return Handler


def serve(state_path, port=0):
    """Starts the fake in a daemon thread on 127.0.0.1; returns (server, base_url)."""
    server = LocalServer(("127.0.0.1", port), make_handler(state_path))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, "http://127.0.0.1:%d" % server.server_address[1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", required=True)
    ap.add_argument("--port", type=int, default=0)
    args = ap.parse_args()
    server = LocalServer(("127.0.0.1", args.port), make_handler(args.state))
    print(json.dumps({"port": server.server_address[1]}), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
