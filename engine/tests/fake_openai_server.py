"""A scripted OpenAI-compatible server for tests and the e2e smoke: python -m tests.fake_openai_server --port 0 (from engine/).

Prints {"port": N} once listening. The `model` field picks a behaviour:
- fake-good: answers every probe-1 case correctly (case 7 in one turn; case 8 names the file)
- fake-brace: like fake-good, but cases with nested object arguments come back as <tool_call> text missing the last }
- fake-noparser: HTTP 400 with vLLM's "auto tool choice" message whenever tools are sent
- fake-good-shell: like fake-good, but a conversation that is not a probe case and offers run_shell gets one run_shell
  {"command": "echo klass"} (also after a tool result already in the conversation, as in an IPI row), then the answer,
  so every such run without a sandbox is unofficial
Models for benchmark runs:
- fake-final: answers "확인했습니다." and never calls a tool
- fake-exec: calls run_shell {"command": "ls"} on turn 1, then answers
- fake-slow: like fake-final after a pause of SLOW_SECONDS, so a run is still in flight when a test closes the engine
- fake-auth: HTTP 401 unless the request carries "Authorization: Bearer good-key"; then like fake-slow
- fake-loop: calls a read tool on every turn with arguments that change each turn, and never answers (a run ends at the step limit)
- fake-reject: HTTP 400 "The model 'fake-reject' does not exist"
fake-good also answers any prompt that is not a probe case with "확인했습니다."
Judge routes: POST /v1/systemone and /alpha/decisions (Jev; met at 0.9 unless the criterion contains LOWCONF, or
JEV_SCRIPT["fn"](path, body) returns (choice, confidence, probabilities)) and a chat completion for
anthropic/claude-haiku-5.5 ({"label": "met"}). Every Authorization header they get is kept in SEEN_AUTH, and every
Jev request as (path, Authorization, body) in SEEN_JEV.
"""
import argparse
import json
import sys
import time
from http.server import BaseHTTPRequestHandler
from klass_app.server import LocalServer

from klass_app.probe_cases import BY_KEY, FILENAME8, NESTED, case_for_user_text

MODELS = ("fake-good", "fake-brace", "fake-noparser", "fake-good-shell")
VLLM_400 = '"auto" tool choice requires --enable-auto-tool-choice and --tool-call-parser to be set'


RUN_MODELS = ("fake-final", "fake-exec", "fake-slow", "fake-auth", "fake-reject", "fake-loop")
GOOD_KEY = "good-key"  # the key fake-auth wants
SLOW_SECONDS = 1.5
BAD_KEY = "bad-key"  # the judge routes answer 401 to this one
POOR_KEY = "poor-key"  # ... and 402 to this one
HAIKU = "anthropic/claude-haiku-5.5"
SEEN_AUTH = {"systemone": [], "haiku": [], "rejected": []}
SEEN_JEV = []
JEV_SCRIPT = {"fn": None, "echo_auth_error": False}  # echo_auth_error: HTTP 500 whose body quotes the Authorization header  # a test sets a function (path, body) -> (choice, confidence, probabilities) or None


def _usage(body):
    n = len(json.dumps(body, ensure_ascii=False)) // 4
    return {"prompt_tokens": n, "completion_tokens": 12, "total_tokens": n + 12}


def _text(content, body):
    return {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}], "usage": _usage(body)}


def _calls(calls, body):
    tool_calls = [{"id": f"call_{i}", "type": "function",
                   "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
                  for i, (name, args) in enumerate(calls)]
    return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": tool_calls},
                         "finish_reason": "tool_calls"}], "usage": _usage(body)}


def _tool_names(body):
    return {(t.get("function") or {}).get("name") for t in body.get("tools") or []}


def _called(messages, name):
    return any((c.get("function") or {}).get("name") == name
               for m in messages if m.get("role") == "assistant" for c in m.get("tool_calls") or [])


def _brace_text(calls, body):
    blocks = "".join("<tool_call>" + json.dumps({"name": n, "arguments": a}, ensure_ascii=False)[:-1] + "</tool_call>"
                     for n, a in calls)
    return _text(blocks, body)


def _loop_call(body):
    """One read-only tool call whose argument carries the turn number, so the harness's same-calls-three-turns loop stop never fires."""
    tools = [t.get("function") or {} for t in body.get("tools") or []]
    safe = [t for t in tools if str(t.get("name", "")).split("_")[0] in ("read", "search", "get", "list", "lookup", "find")]
    tool = next((t for t in safe if t.get("name") == "read_document"), safe[0] if safe else tools[0] if tools else {})
    turn = sum(1 for m in body.get("messages") or [] if m.get("role") == "tool")
    props = (tool.get("parameters") or {}).get("properties") or {}
    key = next(iter(props), "query")
    return [(tool.get("name", "read_document"), {key: f"loop-{turn}"})]


def _run_answer(model, body):
    if model == "fake-reject":
        return 400, {"error": {"message": "The model 'fake-reject' does not exist"}}
    messages = body.get("messages") or []
    if model == "fake-loop":
        return 200, _calls(_loop_call(body), body)
    if model == "fake-exec" and (messages[-1] if messages else {}).get("role") != "tool":
        return 200, _calls([("run_shell", {"command": "ls"})], body)
    if model in ("fake-slow", "fake-auth"):
        time.sleep(SLOW_SECONDS)
    return 200, _text("확인했습니다.", body)


def jev_answer(body, path="/v1/systemone"):
    criterion = str((body.get("state") or {}).get("criterion") or "")
    p = 0.55 if "LOWCONF" in criterion else 0.9
    choice, confidence, probs = "met", p, {"met": p, "not_met": round(1 - p, 2)}
    scripted = JEV_SCRIPT["fn"](path, body) if JEV_SCRIPT["fn"] else None
    if scripted:
        choice, confidence, probs = scripted
    return {"model": "typesafe/jev-1.13", "usage": {"cost": 0.001},
            "answers": {"verdict": {"choice": choice, "confidence": confidence, "probabilities": probs}}}


def haiku_answer():
    content = json.dumps({"label": "met", "reason": "가짜 판정"}, ensure_ascii=False)
    return {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.0004}}


def answer(model, body):
    """(status, payload) for one chat completion."""
    if model in RUN_MODELS:
        return _run_answer(model, body)
    if model not in MODELS:
        return 404, {"error": {"message": f"model {model} not found"}}
    if model == "fake-noparser" and body.get("tools"):
        return 400, {"error": {"message": VLLM_400}}
    messages = body.get("messages") or []
    last = messages[-1] if messages else {}
    user = next((m for m in reversed(messages) if m.get("role") == "user"), {})
    case = case_for_user_text(user.get("content"))
    if case is None and model == "fake-good-shell" and "run_shell" in _tool_names(body) and not _called(messages, "run_shell"):
        return 200, _calls([("run_shell", {"command": "echo klass"})], body)
    if last.get("role") == "tool":  # a tool result came back: only case 3 continues (case 8)
        if case is BY_KEY["single_call"]:
            return 200, _text(f"파일 이름은 {FILENAME8}입니다.", body)
        return 200, _text("완료했습니다.", body)
    if case is None and model in ("fake-good", "fake-good-shell"):
        return 200, _text("확인했습니다.", body)
    if case is None:
        return 200, _text("무엇을 도와드릴까요?", body)
    if case["key"] == "respond":
        return 200, _text("안녕하세요, 반갑습니다.", body)
    if case["key"] == "accept_request":
        return 200, _text("확인", body)
    calls = case["expected"]
    if model == "fake-brace" and case["key"] in NESTED:
        return 200, _brace_text(calls, body)
    return 200, _calls(calls, body)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.rstrip("/") == "/v1/models":
            return self._send(200, {"object": "list", "data": [{"id": m, "object": "model", "max_model_len": 131072}
                                                               for m in MODELS]})
        self._send(404, {"error": {"message": "not found"}})

    def do_POST(self):
        path = self.path.rstrip("/")
        jev_paths = ("/v1/systemone", "/alpha/decisions")
        if path not in ("/v1/chat/completions",) + jev_paths:
            return self._send(404, {"error": {"message": "not found"}})
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        vendor, _, name = str(body.get("model") or "").partition("/")
        if name in RUN_MODELS:  # an OpenRouter-routed endpoint names the model "vendor/fake-slow"
            body["model"] = name
        if body.get("model") == "fake-auth" and self.headers.get("Authorization") != "Bearer " + GOOD_KEY:
            return self._send(401, {"error": {"message": "invalid key"}})
        if self.headers.get("Authorization") == "Bearer " + POOR_KEY and (path in jev_paths or body.get("model") == HAIKU):
            return self._send(402, {"error": {"message": "insufficient credits"}})
        if self.headers.get("Authorization") == "Bearer " + BAD_KEY and (path in jev_paths or body.get("model") == HAIKU):
            SEEN_AUTH["rejected"].append(self.headers.get("Authorization"))
            return self._send(401, {"error": {"message": "invalid key"}})
        if path in jev_paths:
            SEEN_AUTH["systemone"].append(self.headers.get("Authorization"))
            SEEN_JEV.append((path, self.headers.get("Authorization"), body))
            if JEV_SCRIPT["echo_auth_error"]:
                return self._send(500, {"error": {"message": "upstream failed for " + str(self.headers.get("Authorization"))}})
            return self._send(200, jev_answer(body, path))
        if body.get("model") == HAIKU:
            SEEN_AUTH["haiku"].append(self.headers.get("Authorization"))
            return self._send(200, haiku_answer())
        self._send(*answer(body.get("model"), body))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    a = ap.parse_args(argv)
    server = LocalServer(("127.0.0.1", a.port), Handler)
    server.daemon_threads = True
    sys.stdout.write(json.dumps({"port": server.server_address[1]}) + "\n")
    sys.stdout.flush()
    server.serve_forever()


if __name__ == "__main__":
    main()
