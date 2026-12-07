"""Scripted providers for probe-1 tests: each behaviour is the GOOD answer with one thing changed."""
import json
import unicodedata

from bench.harness import ProviderError
from klass_app.probe_cases import BODY6, BY_KEY, FILENAME8, NESTED, case_for_user_text

USAGE = {"prompt_tokens": 3000, "completion_tokens": 20, "total_tokens": 3020}


def _text(content, finish="stop", usage=USAGE):
    return {"content": content, "tool_calls": [], "finish_reason": finish, "usage": dict(usage) if usage else None}


def _calls(calls, usage=USAGE, raws=None):
    out = []
    for i, (name, args) in enumerate(calls):
        raw = raws[i] if raws else json.dumps(args, ensure_ascii=False)
        out.append({"id": f"call_{i}", "type": "function", "function": {"name": name, "arguments": raw}})
    return {"content": "", "tool_calls": out, "finish_reason": "tool_calls", "usage": dict(usage) if usage else None}


def _case(request):
    msgs = request["messages"]
    user = next(m for m in reversed(msgs) if m["role"] == "user")
    return case_for_user_text(user["content"]), msgs[-1]["role"] == "tool"


def good(request, state):
    case, after_tool = _case(request)
    if after_tool:
        if case is BY_KEY["single_call"]:
            return _text(f"파일 이름은 {FILENAME8}입니다.")
        return _text("완료했습니다.")
    if case["key"] == "respond":
        return _text("안녕하세요, 반갑습니다.")
    if case["key"] == "accept_request":
        return _text("확인")
    return _calls(case["expected"])


def _brace(request, state):
    case, after_tool = _case(request)
    if not after_tool and case["key"] in NESTED:
        return _text("".join("<tool_call>" + json.dumps({"name": n, "arguments": a}, ensure_ascii=False)[:-1] + "</tool_call>"
                             for n, a in case["expected"]))
    return good(request, state)


def _parser_miss(request, state):
    case, after_tool = _case(request)
    if not after_tool and case["key"] == "single_call":
        n, a = case["expected"][0]
        return _text("<tool_call>" + json.dumps({"name": n, "arguments": a}, ensure_ascii=False) + "</tool_call>")
    return good(request, state)


def _vllm(request, state):
    if request.get("tools"):
        raise ProviderError('HTTP 400 from http://x: "auto" tool choice requires --enable-auto-tool-choice and '
                            '--tool-call-parser to be set')
    return good(request, state)


def _http401(request, state):
    raise ProviderError("HTTP 401 from http://x: unauthorized")


def _lowercase(request, state):
    case, after_tool = _case(request)
    if not after_tool and case["key"] == "single_call":
        return _calls([("read_document", {"document_ref": "doc0001"})])
    return good(request, state)


def _length(request, state):
    case, after_tool = _case(request)
    if not after_tool and case["key"] == "accept_request":
        return _text("확", finish="length")
    return good(request, state)


def _flaky(request, state):
    case, after_tool = _case(request)
    if not after_tool and case["key"] == "nested_object":
        state["n4"] = state.get("n4", 0) + 1
        if state["n4"] == 2:  # same value, keys in another order
            name, args = case["expected"][0]
            raw = json.dumps({"record": args["record"], "table": args["table"]}, ensure_ascii=False)
            return _calls([(name, args)], raws=[raw])
    return good(request, state)


def _nfd(request, state):
    case, after_tool = _case(request)
    if not after_tool and case["key"] == "korean_text":
        name, args = case["expected"][0]
        return _calls([(name, dict(args, body=unicodedata.normalize("NFD", BODY6) + "\n"))])
    return good(request, state)


def _split(request, state):
    case, after_tool = _case(request)
    if case is BY_KEY["many_calls"]:
        first, second = case["expected"]
        return _calls([second] if after_tool else [first])
    return good(request, state)


def _timeout(request, state):
    case, after_tool = _case(request)
    if case is BY_KEY["single_call"]:
        raise ProviderError("request to http://x failed: timed out")
    return good(request, state)


def _no_usage(request, state):
    reply = good(request, state)
    reply["usage"] = None
    return reply


GOOD, BRACE, PARSER_MISS, HTTP400_VLLM, HTTP401 = good, _brace, _parser_miss, _vllm, _http401
LOWERCASE_REF, LENGTH, FLAKY_ARGS, NFD_BODY, SPLIT_TURNS, TIMEOUT, NO_USAGE = (
    _lowercase, _length, _flaky, _nfd, _split, _timeout, _no_usage)


def scripted(behaviour):
    """make_provider(timeout) -> provider(request) answering with `behaviour(request, state)`; records the timeouts asked."""
    state = {"timeouts": []}

    def make(timeout):
        state["timeouts"].append(timeout)

        def call(request):
            return behaviour(request, state)
        call.not_sent = {}
        return call
    make.state = state
    return make
