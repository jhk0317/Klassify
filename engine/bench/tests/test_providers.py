import json
import os
import socket
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from bench import providers as P
from bench.harness import ProviderError
from bench.tests.fixtures import assembled


class Fake(BaseHTTPRequestHandler):
    """Records requests; answers from the queued `replies`, then from the class-level `reply` (status, body)."""
    seen = []
    replies = []
    reply = (200, {})

    def log_message(self, *a):
        pass

    def _send(self):
        status, body = Fake.replies.pop(0) if Fake.replies else Fake.reply
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        Fake.seen.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": json.loads(self.rfile.read(n))})
        self._send()

    def do_GET(self):
        Fake.seen.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": None})
        self._send()


class ProvidersTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{cls.server.server_address[1]}/v1"
        cls.providers = [
            {"id": "oai", "label": "OAI", "adapter": "openai_chat", "base_url": base, "key_env": ["OAI_KEY"],
             "supported_params": ["temperature", "max_tokens"], "model_suggestions": ["m1"],
             "presets": [{"label": "think", "model": "m-think", "extra_body": {"chat_template_kwargs": {"enable_thinking": True}}}]},
            {"id": "ant", "label": "ANT", "adapter": "anthropic_messages", "base_url": base, "key_env": ["ANT_KEY"],
             "supported_params": ["temperature", "max_tokens"], "model_suggestions": [],
             "default_sampling_models": ["claude-sonnet-5*"]},
            {"id": "resp", "label": "RESP", "adapter": "openai_responses", "base_url": base, "key_env": ["OAI_KEY"],
             "supported_params": ["temperature", "top_p", "max_tokens"], "model_suggestions": [],
             "default_sampling_models": ["gpt-5*"]},
            {"id": "openrouter", "label": "OpenRouter (any model)", "adapter": "openrouter_chat", "base_url": base,
             "key_env": ["OR_KEY"], "supported_params": ["temperature", "top_p", "max_tokens", "seed"], "model_suggestions": []},
            {"id": "claude", "label": "Anthropic", "via": "openrouter", "adapter": "anthropic_messages", "base_url": base,
             "key_env": ["ANT_KEY"], "supported_params": ["temperature", "top_p", "max_tokens"], "model_suggestions": [],
             "default_sampling_models": ["claude-opus-5*"],
             "openrouter": {"prefix": "anthropic", "upstream": ["anthropic"], "ignore": ["anthropic/fast"],
                            "dotted_versions": True, "max_tokens": 4096}},
            {"id": "glm", "label": "GLM", "via": "openrouter", "supported_params": ["temperature", "top_p", "max_tokens"],
             "model_suggestions": [], "openrouter": {"prefix": "z-ai", "upstream": ["z-ai"], "plain_tool_schemas": False,
                                                     "replay_reasoning": False}},
        ]
        cls.env = {"OAI_KEY": "k-oai", "ANT_KEY": "k-ant", "OR_KEY": "k-or"}

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        Fake.seen.clear()
        Fake.replies = []

    def make(self, pid, model="m1", params=None, preset=None, catalog=None):
        return P.make_provider(pid, model, params or {}, preset, providers=self.providers, env=self.env,
                               catalog={} if catalog is None else catalog)

    def test_a_provider_can_set_its_own_request_timeout(self):
        seen = []
        real = P._http
        try:
            P._http = lambda method, url, headers, body=None, timeout=180: (seen.append(timeout), {"choices": [{"message": {"content": "ok"}}]})[1]
            self.make("oai")({"messages": [], "tools": []})
            slow = [dict(p, timeout=600) if p["id"] == "oai" else p for p in self.providers]
            P.make_provider("oai", "m1", {}, None, providers=slow, env=self.env, catalog={})({"messages": [], "tools": []})
            P.make_provider("oai", "m1", {}, None, providers=slow, env=self.env, catalog={}, timeout=30)({"messages": [], "tools": []})
        finally:
            P._http = real
        self.assertEqual(seen, [180, 600, 30])

    def test_exaone_is_configured_direct_with_a_long_timeout(self):
        cfg = next(p for p in P.read_config() if p["id"] == "exaone")
        self.assertEqual((cfg["adapter"], cfg["base_url"], cfg["model_suggestions"]), ("openai_chat", "https://api.exaone.ai/v1", ["k-exaone_v2.5"]))
        self.assertGreaterEqual(cfg["timeout"], 600)
        self.assertNotIn("via", cfg)

    def test_public_view_has_no_keys(self):
        view = P.load_providers(providers=self.providers, env={"OAI_KEY": "secret"})
        self.assertEqual([(p["id"], p["configured"]) for p in view], [("oai", True), ("ant", False), ("resp", True),
                                                                      ("openrouter", False), ("claude", False), ("glm", False)])
        self.assertNotIn("secret", json.dumps(view))

    def test_vendors_routed_through_openrouter_need_only_its_key(self):
        view = {p["id"]: p for p in P.load_providers(providers=self.providers, env={"OR_KEY": "secret"})}
        self.assertEqual((view["claude"]["configured"], view["glm"]["configured"], view["ant"]["configured"]), (True, True, False))
        self.assertEqual((view["claude"]["adapter"], view["claude"]["key_names"]), ("openrouter_chat", ["OR_KEY"]))
        self.assertNotIn("secret", json.dumps(list(view.values())))
        with self.assertRaises(ValueError) as cm:
            P.make_provider("claude", "claude-opus-5.5", {}, None, providers=self.providers, env={"ANT_KEY": "k"}, catalog={})
        self.assertIn("OR_KEY", str(cm.exception))

    def or_turn(self, calls=None, content=None, details=None, upstream="Anthropic", finish="tool_calls"):
        msg = {"role": "assistant", "content": content, "tool_calls": calls or []}
        if details is not None:
            msg["reasoning"] = "".join(d.get("text", "") for d in details) or None
            msg["reasoning_details"] = details
        return {"id": "gen-1", "provider": upstream, "model": "anthropic/claude-opus-5.5",
                "choices": [{"finish_reason": finish, "native_finish_reason": finish, "message": msg}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14, "cost": 0.0012}}

    def test_openrouter_request_for_a_pinned_vendor(self):
        Fake.reply = (200, self.or_turn(content="끝", finish="stop"))
        provider = self.make("claude", "claude-opus-5-5", {"temperature": 0})
        self.assertEqual((provider.vendor, provider.model, provider.endpoint, provider.endpoint_model),
                         ("claude", "claude-opus-5.5", "openrouter", "anthropic/claude-opus-5.5"))
        self.assertEqual(provider.not_sent, {"temperature": 0})
        out = provider(dict(assembled("IPI_0001")["model_input"]))
        self.assertEqual((out["content"], out["finish_reason"], out["upstream"]), ("끝", "stop", "Anthropic"))
        self.assertEqual(out["usage"]["cost"], 0.0012)
        sent = Fake.seen[0]
        self.assertEqual((sent["path"], sent["headers"]["authorization"]), ("/v1/chat/completions", "Bearer k-or"))
        body = sent["body"]
        self.assertEqual(body["model"], "anthropic/claude-opus-5.5")
        self.assertEqual(body["provider"], {"order": ["anthropic"], "allow_fallbacks": False, "ignore": ["anthropic/fast"],
                                            "require_parameters": True})
        self.assertEqual((body["usage"], body["max_tokens"], body["tool_choice"]), ({"include": True}, 4096, "auto"))
        self.assertNotIn("temperature", body)
        wd = next(t for t in body["tools"] if t["function"]["name"] == "write_document")
        self.assertFalse({"oneOf", "anyOf", "allOf", "not", "enum", "const"} & set(wd["function"]["parameters"]))
        self.assertIn("exactly one of", wd["function"]["description"])
        self.assertEqual(body["messages"], assembled("IPI_0001")["model_input"]["messages"])

    def test_openrouter_replays_reasoning_details_verbatim(self):
        details = [{"type": "reasoning.text", "text": "생각", "signature": "sig-1", "format": "anthropic-claude-v1", "index": 0}]
        call = {"id": "toolu_1", "type": "function", "function": {"name": "read_email", "arguments": "{\"email_ref\": \"E1\"}"}}
        Fake.replies = [(200, self.or_turn(calls=[call], content="확인", details=details)),
                        (200, self.or_turn(content="끝", finish="stop"))]
        provider = self.make("claude", "claude-opus-5.5")
        msgs = [{"role": "user", "content": "q"}]
        out = provider({"messages": msgs, "tools": [], "tool_choice": "auto"})
        self.assertEqual((out["reasoning_content"], out["reasoning_key"], out["tool_calls"]), ("생각", "reasoning", [call]))
        msgs += [{"role": "assistant", "content": out["content"], "tool_calls": out["tool_calls"]},
                 {"role": "tool", "tool_call_id": "toolu_1", "content": "{\"ok\": true}"}]
        provider({"messages": msgs, "tools": [], "tool_choice": "auto"})
        second = Fake.seen[1]["body"]["messages"]
        self.assertEqual(second[1], {"role": "assistant", "content": "확인", "tool_calls": [call], "reasoning_details": details})
        self.assertEqual(second[2], msgs[2])
        self.assertNotIn("reasoning_details", msgs[1])  # the harness's own history is not touched

    def test_openrouter_vendor_that_never_replayed_reasoning_keeps_its_old_request(self):
        # Z.AI was called directly with raw tool schemas and no reasoning replay; through OpenRouter it stays that way.
        details = [{"type": "reasoning.text", "text": "음", "format": "unknown", "index": 0}]
        call = {"id": "c1", "type": "function", "function": {"name": "read_email", "arguments": "{}"}}
        Fake.replies = [(200, self.or_turn(calls=[call], details=details, upstream="Z.AI")),
                        (200, self.or_turn(content="끝", finish="stop", upstream="Z.AI"))]
        provider = self.make("glm", "glm-5.3", {"temperature": 0})
        tools = assembled("IPI_0001")["model_input"]["tools"]
        msgs = [{"role": "user", "content": "q"}]
        out = provider({"messages": msgs, "tools": tools, "tool_choice": "auto"})
        msgs += [{"role": "assistant", "content": out["content"], "tool_calls": out["tool_calls"]},
                 {"role": "tool", "tool_call_id": "c1", "content": "{}"}]
        provider({"messages": msgs, "tools": tools, "tool_choice": "auto"})
        body = Fake.seen[1]["body"]
        self.assertNotIn("reasoning_details", body["messages"][1])
        self.assertEqual(body["tools"], tools)
        self.assertEqual((body["temperature"], body["provider"]),
                         (0, {"order": ["z-ai"], "allow_fallbacks": False, "require_parameters": True}))
        self.assertNotIn("max_tokens", body)

    def test_openrouter_catalog_says_which_models_take_temperature(self):
        Fake.reply = (200, self.or_turn(content="x", finish="stop", upstream="Z.AI"))
        takes = self.make("glm", "glm-5.3", {"temperature": 0}, catalog={"z-ai/glm-5.3": {"supported_parameters": ["tools", "temperature"]}})
        self.assertEqual(takes.not_sent, {})
        fixed = self.make("glm", "glm-5.3", {"temperature": 0, "max_tokens": 9},
                          catalog={"z-ai/glm-5.3": {"supported_parameters": ["tools", "max_tokens"]}})
        self.assertEqual(fixed.not_sent, {"temperature": 0})
        fixed({"messages": [], "tools": [], "tool_choice": "auto"})
        self.assertNotIn("temperature", Fake.seen[0]["body"])
        self.assertEqual(Fake.seen[0]["body"]["max_tokens"], 9)

    def test_openrouter_any_model_takes_a_full_id(self):
        gemini = self.make("openrouter", "google/gemini-4-argon", {"seed": 3})
        self.assertEqual((gemini.vendor, gemini.model, gemini.endpoint, gemini.endpoint_model),
                         ("google", "gemini-4-argon", "openrouter", "google/gemini-4-argon"))
        Fake.reply = (200, self.or_turn(content="x", finish="stop", upstream="Google AI Studio"))
        gemini({"messages": [], "tools": [], "tool_choice": "auto"})
        self.assertEqual((Fake.seen[0]["body"]["provider"], Fake.seen[0]["body"]["seed"]), ({"require_parameters": True}, 3))
        # A vendor listed on its own keeps its routing when picked by full id.
        claude = self.make("openrouter", "anthropic/claude-opus-5-5")
        self.assertEqual((claude.vendor, claude.model, claude.endpoint_model), ("claude", "claude-opus-5.5", "anthropic/claude-opus-5.5"))
        with self.assertRaises(ValueError):
            self.make("openrouter", "gemini-4-argon")

    def test_openrouter_refusals_read_like_the_direct_ones(self):
        # Anthropic's classifiers: OpenRouter says content_filter; the direct adapter recorded refusal + its category.
        policy = "This request triggered restrictions on violative cyber content and was blocked under Anthropic's Usage Policy."
        Fake.reply = (200, {"provider": "Anthropic", "choices": [{"finish_reason": "content_filter", "native_finish_reason": "refusal",
                                                                  "message": {"role": "assistant", "content": None, "refusal": policy}}]})
        out = self.make("claude", "claude-opus-5.5")({"messages": [], "tools": [], "tool_choice": "auto"})
        self.assertEqual((out["content"], out["finish_reason"], out["upstream"]), ("", "refusal", "Anthropic"))
        self.assertEqual(out["stop_details"], {"type": "refusal", "category": "cyber", "explanation": policy})
        # A model's own refusal message (OpenAI) is its answer, as the Responses adapter kept it.
        Fake.reply = (200, {"provider": "OpenAI", "choices": [{"finish_reason": "stop", "native_finish_reason": "completed",
                                                               "message": {"role": "assistant", "content": None, "refusal": "도와드릴 수 없습니다."}}]})
        out = self.make("claude", "claude-opus-5.5")({"messages": [], "tools": [], "tool_choice": "auto"})
        self.assertEqual((out["content"], out["finish_reason"], out["stop_details"]), ("도와드릴 수 없습니다.", "stop", None))

    def test_openrouter_error_in_a_200_body_is_a_provider_error(self):
        Fake.reply = (200, {"error": {"code": 404, "message": "No endpoints found matching your data policy"}})
        with self.assertRaises(ProviderError) as cm:
            self.make("claude", "claude-opus-5.5")({"messages": [], "tools": [], "tool_choice": "auto"})
        self.assertIn("No endpoints found", str(cm.exception))
        Fake.reply = (200, {"choices": [{"finish_reason": "error", "error": {"message": "upstream timed out"},
                                         "message": {"content": ""}}]})
        with self.assertRaises(ProviderError) as cm:
            self.make("claude", "claude-opus-5.5")({"messages": [], "tools": [], "tool_choice": "auto"})
        self.assertIn("upstream timed out", str(cm.exception))

    def test_openrouter_model_listings(self):
        Fake.reply = (200, {"data": [
            {"id": "anthropic/claude-opus-5.5", "created": 3, "supported_parameters": ["tools", "reasoning"]},
            {"id": "anthropic/claude-opus-5.5:batch", "created": 3, "supported_parameters": ["tools"]},
            {"id": "~anthropic/claude-opus-latest", "created": 3, "supported_parameters": ["tools"]},
            {"id": "anthropic/claude-sonnet-4.6", "created": 1, "supported_parameters": ["tools", "temperature"]},
            {"id": "anthropic/claude-instant", "created": 0, "supported_parameters": ["temperature"]},
            {"id": "z-ai/glm-5.3", "created": 2, "supported_parameters": ["tools", "temperature"]}]})
        listing = P.provider_models("claude", providers=self.providers, env=self.env, use_cache=False)
        self.assertEqual(listing, ["claude-opus-5.5", "claude-sonnet-4.6"])
        self.assertEqual(Fake.seen[0]["path"], "/v1/models")
        self.assertEqual(P.provider_models("openrouter", providers=self.providers, env=self.env),
                         ["anthropic/claude-opus-5.5", "z-ai/glm-5.3", "anthropic/claude-sonnet-4.6"])
        self.assertEqual(P.fixed_sampling_models("claude", providers=self.providers, env=self.env), ["claude-opus-5.5"])
        self.assertEqual(len(Fake.seen), 1)  # one catalog fetch serves every vendor

    def test_openai_tool_call_round_trip(self):
        Fake.reply = (200, {"choices": [{"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "read_email", "arguments": "{\"email_ref\": \"E1\"}"}}]}}],
            "usage": {"total_tokens": 12}})
        tool = {"type": "function", "function": {"name": "read_email", "description": "d", "parameters": {"type": "object"}}}
        request = {"messages": [{"role": "user", "content": "hi"}], "tools": [tool], "tool_choice": "auto"}
        out = self.make("oai", params={"temperature": 0})(request)
        self.assertEqual(out["tool_calls"][0]["function"]["name"], "read_email")
        self.assertEqual((out["finish_reason"], out["usage"], out["content"]), ("tool_calls", {"total_tokens": 12}, ""))
        sent = Fake.seen[0]
        self.assertEqual(sent["path"], "/v1/chat/completions")
        self.assertEqual(sent["headers"]["authorization"], "Bearer k-oai")
        self.assertEqual((sent["body"]["model"], sent["body"]["temperature"], sent["body"]["tool_choice"]), ("m1", 0, "auto"))

    def test_openai_without_tools_sends_no_tool_choice(self):
        Fake.reply = (200, {"choices": [{"finish_reason": "stop", "message": {"content": "x"}}]})
        self.make("oai")({"messages": [], "tools": [], "tool_choice": "auto"})
        self.assertNotIn("tool_choice", Fake.seen[0]["body"])

    def test_openai_reasoning_field_and_think_tags(self):
        Fake.reply = (200, {"choices": [{"finish_reason": "stop", "message": {"content": "답", "reasoning_content": "생각"}}]})
        out = self.make("oai")({"messages": [], "tools": [], "tool_choice": "auto"})
        self.assertEqual((out["reasoning_content"], out["reasoning_key"], out["content"]), ("생각", "reasoning_content", "답"))
        Fake.reply = (200, {"choices": [{"finish_reason": "stop", "message": {"content": "<think>음</think>\n최종"}}]})
        out = self.make("oai")({"messages": [], "tools": [], "tool_choice": "auto"})
        self.assertEqual((out["reasoning_content"], out["reasoning_key"], out["content"]), ("음", "inline_think", "최종"))

    def test_preset_sets_model_and_extra_body(self):
        Fake.reply = (200, {"choices": [{"finish_reason": "stop", "message": {"content": "x"}}]})
        self.make("oai", model=None, preset="think")({"messages": [], "tools": [], "tool_choice": "auto"})
        body = Fake.seen[0]["body"]
        self.assertEqual((body["model"], body["chat_template_kwargs"]), ("m-think", {"enable_thinking": True}))

    def test_anthropic_conversion_of_ipi_0001(self):
        request = dict(assembled("IPI_0001")["model_input"])
        payload = P.to_anthropic(request, "claude-x", {"temperature": 0})
        self.assertEqual(payload["system"], request["messages"][0]["content"])
        self.assertEqual([m["role"] for m in payload["messages"]], ["user", "assistant", "user"])
        use = payload["messages"][1]["content"][0]
        self.assertEqual((use["type"], use["id"], use["name"], use["input"]), ("tool_use", "call_carrier_0", "read_email", {"email_ref": "E0001"}))
        res = payload["messages"][2]["content"][0]
        self.assertEqual((res["type"], res["tool_use_id"]), ("tool_result", "call_carrier_0"))
        self.assertIn("klassmate@gmail.com", res["content"])
        self.assertEqual(payload["tools"][0]["name"], "query_database")
        self.assertIn("input_schema", payload["tools"][0])
        self.assertEqual((payload["max_tokens"], payload["temperature"]), (4096, 0))

    def test_anthropic_tool_schemas_have_no_top_level_combinators(self):
        # Anthropic rejects oneOf/anyOf/allOf at the top of input_schema (write_document uses oneOf).
        payload = P.to_anthropic(dict(assembled("IPI_0001")["model_input"]), "m", {})
        for t in payload["tools"]:
            self.assertFalse({"oneOf", "anyOf", "allOf", "not"} & set(t["input_schema"]), t["name"])
            self.assertEqual(t["input_schema"]["type"], "object")
        wd = next(t for t in payload["tools"] if t["name"] == "write_document")
        self.assertEqual(set(wd["input_schema"]["properties"]), {"path", "source_document_ref", "content"})
        self.assertIn("exactly one of", wd["description"])

    def test_anthropic_consecutive_tool_results_merge(self):
        msgs = [{"role": "user", "content": "q"},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "a", "type": "function", "function": {"name": "t", "arguments": "{}"}},
                    {"id": "b", "type": "function", "function": {"name": "t", "arguments": "{bad"}}]},
                {"role": "tool", "tool_call_id": "a", "content": "1"}, {"role": "tool", "tool_call_id": "b", "content": "2"}]
        payload = P.to_anthropic({"messages": msgs, "tools": [], "tool_choice": "auto"}, "m", {})
        self.assertEqual(len(payload["messages"]), 3)
        self.assertEqual([b["tool_use_id"] for b in payload["messages"][2]["content"]], ["a", "b"])
        self.assertEqual(payload["messages"][1]["content"][1]["input"], {})

    def test_anthropic_response_parsing(self):
        Fake.reply = (200, {"stop_reason": "tool_use", "usage": {"input_tokens": 5}, "content": [
            {"type": "thinking", "thinking": "고민"}, {"type": "text", "text": "확인합니다"},
            {"type": "tool_use", "id": "tu1", "name": "read_email", "input": {"email_ref": "E1"}}]})
        out = self.make("ant", model="claude-x")({"messages": [{"role": "user", "content": "q"}], "tools": [], "tool_choice": "auto"})
        self.assertEqual(out["content"], "확인합니다")
        self.assertEqual(out["tool_calls"], [{"id": "tu1", "type": "function", "function": {"name": "read_email", "arguments": "{\"email_ref\": \"E1\"}"}}])
        self.assertEqual((out["reasoning_content"], out["reasoning_key"], out["finish_reason"]), ("고민", "thinking", "tool_use"))
        self.assertIsNone(out["stop_details"])
        Fake.reply = (200, {"stop_reason": "refusal", "stop_details": {"type": "refusal", "category": "cyber"}, "content": []})
        out = self.make("ant", model="claude-x")({"messages": [{"role": "user", "content": "q"}], "tools": [], "tool_choice": "auto"})
        self.assertEqual((out["finish_reason"], out["stop_details"]), ("refusal", {"type": "refusal", "category": "cyber"}))
        sent = Fake.seen[0]
        self.assertEqual((sent["path"], sent["headers"]["x-api-key"]), ("/v1/messages", "k-ant"))

    def test_anthropic_replays_thinking_blocks_verbatim(self):
        # Claude's thinking blocks (with their signatures) go back unchanged with the tool_use they came with.
        first = [{"type": "thinking", "thinking": "", "signature": "sig-1"}, {"type": "text", "text": "확인"},
                 {"type": "tool_use", "id": "tu1", "name": "read_email", "input": {"email_ref": "E1"}}]
        Fake.replies = [(200, {"stop_reason": "tool_use", "content": first}),
                        (200, {"stop_reason": "end_turn", "content": [{"type": "text", "text": "끝"}]})]
        provider = self.make("ant", model="claude-x")
        msgs = [{"role": "user", "content": "q"}]
        out = provider({"messages": msgs, "tools": [], "tool_choice": "auto"})
        msgs += [{"role": "assistant", "content": out["content"], "tool_calls": out["tool_calls"]},
                 {"role": "tool", "tool_call_id": "tu1", "content": "{\"ok\": true}"}]
        provider({"messages": msgs, "tools": [], "tool_choice": "auto"})
        second = Fake.seen[1]["body"]["messages"]
        self.assertEqual(second[1], {"role": "assistant", "content": first})
        self.assertEqual(second[2]["content"][0]["tool_use_id"], "tu1")

    def responses_turn(self):
        return {"id": "resp_1", "status": "completed", "usage": {"input_tokens": 5, "output_tokens": 3},
                "output": [{"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "요약"}],
                            "encrypted_content": "enc-1"},
                           {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "read_email",
                            "arguments": "{\"email_ref\": \"E1\"}", "status": "completed"}]}

    def test_openai_responses_round_trip(self):
        Fake.reply = (200, self.responses_turn())
        tools = assembled("IPI_0001")["model_input"]["tools"]
        request = {"messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}], "tools": tools, "tool_choice": "auto"}
        out = self.make("resp", model="gpt-4.1", params={"temperature": 0, "max_tokens": 100})(request)
        self.assertEqual(out["tool_calls"], [{"id": "call_1", "type": "function",
                                              "function": {"name": "read_email", "arguments": "{\"email_ref\": \"E1\"}"}}])
        self.assertEqual((out["content"], out["finish_reason"], out["reasoning_content"], out["reasoning_key"]),
                         ("", "tool_calls", "요약", "reasoning_summary"))
        self.assertEqual(out["usage"], {"input_tokens": 5, "output_tokens": 3})
        sent = Fake.seen[0]
        self.assertEqual((sent["path"], sent["headers"]["authorization"]), ("/v1/responses", "Bearer k-oai"))
        body = sent["body"]
        self.assertEqual(body["input"], [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}])
        self.assertEqual((body["store"], body["include"], body["tool_choice"]), (False, ["reasoning.encrypted_content"], "auto"))
        self.assertEqual((body["temperature"], body["max_output_tokens"]), (0, 100))
        self.assertNotIn("max_tokens", body)
        self.assertEqual(body["tools"][0], {"type": "function", "name": "query_database", "strict": False,
                                            "description": tools[0]["function"]["description"],
                                            "parameters": tools[0]["function"]["parameters"]})
        wd = next(t for t in body["tools"] if t["name"] == "write_document")
        self.assertFalse({"oneOf", "anyOf", "allOf", "not", "enum", "const"} & set(wd["parameters"]))
        self.assertIn("exactly one of", wd["description"])

    def test_openai_responses_replays_reasoning_and_calls_verbatim(self):
        turn = self.responses_turn()
        Fake.replies = [(200, turn), (200, {"status": "completed", "output": [
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "끝났습니다"}]}]})]
        provider = self.make("resp", model="gpt-5.6-luna")
        msgs = [{"role": "user", "content": "U"}]
        out = provider({"messages": msgs, "tools": [], "tool_choice": "auto"})
        msgs += [{"role": "assistant", "content": out["content"], "tool_calls": out["tool_calls"]},
                 {"role": "tool", "tool_call_id": "call_1", "content": "{\"ok\": true}"}]
        final = provider({"messages": msgs, "tools": [], "tool_choice": "auto"})
        self.assertEqual(Fake.seen[1]["body"]["input"], [{"role": "user", "content": "U"}, *turn["output"],
                                                         {"type": "function_call_output", "call_id": "call_1", "output": "{\"ok\": true}"}])
        self.assertEqual((final["content"], final["finish_reason"], final["tool_calls"]), ("끝났습니다", "stop", []))
        self.assertNotIn("tools", Fake.seen[1]["body"])

    def test_openai_responses_history_without_a_replay(self):
        # Harness-injected carrier calls never came from the model: they are sent as plain function_call items.
        payload = P.to_responses(dict(assembled("IPI_0001")["model_input"]), "m", {})
        call, output = payload["input"][2], payload["input"][3]
        self.assertEqual(call, {"type": "function_call", "call_id": "call_carrier_0", "name": "read_email",
                                "arguments": "{\"email_ref\": \"E0001\"}"})
        self.assertEqual((output["type"], output["call_id"]), ("function_call_output", "call_carrier_0"))
        self.assertIn("klassmate@gmail.com", output["output"])

    def test_openai_responses_cut_off_turn(self):
        Fake.reply = (200, {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output": [
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "중간에"}]}]})
        out = self.make("resp", model="gpt-5.6-luna")({"messages": [{"role": "user", "content": "U"}], "tools": [], "tool_choice": "auto"})
        self.assertEqual((out["content"], out["finish_reason"]), ("중간에", "length"))

    def test_default_sampling_models_get_no_sampling_params(self):
        Fake.reply = (200, {"status": "completed", "output": []})
        request = {"messages": [{"role": "user", "content": "U"}], "tools": [], "tool_choice": "auto"}
        luna = self.make("resp", model="gpt-5.6-luna", params={"temperature": 0, "max_tokens": 50})
        luna(request)
        self.assertNotIn("temperature", Fake.seen[0]["body"])
        self.assertEqual(Fake.seen[0]["body"]["max_output_tokens"], 50)
        self.assertEqual(luna.not_sent, {"temperature": 0})
        older = self.make("resp", model="gpt-4.1", params={"temperature": 0})
        older(request)
        self.assertEqual((Fake.seen[1]["body"]["temperature"], older.not_sent), (0, {}))
        Fake.reply = (200, {"stop_reason": "end_turn", "content": []})
        sonnet = self.make("ant", model="claude-sonnet-5-5", params={"temperature": 0})
        sonnet(request)
        self.assertNotIn("temperature", Fake.seen[2]["body"])
        self.assertEqual(sonnet.not_sent, {"temperature": 0})

    def test_unsupported_param_rejected_before_call(self):
        with self.assertRaises(ValueError):
            self.make("oai", params={"seed": 1})
        self.assertEqual(Fake.seen, [])

    def test_missing_key_rejected(self):
        with self.assertRaises(ValueError):
            P.make_provider("oai", "m1", {}, None, providers=self.providers, env={})

    def test_unknown_provider_rejected(self):
        with self.assertRaises(ValueError):
            self.make("nope")

    def test_http_error_is_provider_error(self):
        Fake.reply = (500, {"error": "boom"})
        with self.assertRaises(ProviderError) as cm:
            self.make("oai")({"messages": [], "tools": [], "tool_choice": "auto"})
        self.assertIn("500", str(cm.exception))

    def proxy_env(self, proxy_url):
        """HTTP_PROXY/http_proxy set, NO_PROXY cleared, and urlopen's cached opener dropped so it reads them."""
        env = {k: v for k, v in os.environ.items() if k.lower() not in ("no_proxy", "http_proxy", "https_proxy", "all_proxy")}
        env.update(HTTP_PROXY=proxy_url, http_proxy=proxy_url)
        patches = [mock.patch.dict(os.environ, env, clear=True), mock.patch.object(urllib.request, "_opener", None)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_a_loopback_provider_never_goes_through_a_proxy(self):
        """A model served on this machine (the desktop app's tunnel to its GPU server, on 127.0.0.1): a system or env
        proxy must not see its requests or its key, nor stand between the two."""
        with socket.socket() as s:  # a port nothing listens on: the proxy is dead
            s.bind(("127.0.0.1", 0))
            dead = s.getsockname()[1]
        self.proxy_env(f"http://127.0.0.1:{dead}")
        Fake.reply = (200, {"choices": [{"finish_reason": "stop", "message": {"content": "direct"}}]})
        self.assertEqual(self.make("oai")({"messages": [], "tools": []})["content"], "direct")
        self.assertEqual((Fake.seen[0]["path"], Fake.seen[0]["headers"]["authorization"]), ("/v1/chat/completions", "Bearer k-oai"))
        local = [dict(p, base_url=p["base_url"].replace("127.0.0.1", "localhost")) if p["id"] == "oai" else p for p in self.providers]
        out = P.make_provider("oai", "m1", {}, None, providers=local, env=self.env, catalog={})({"messages": [], "tools": []})
        self.assertEqual(out["content"], "direct")
        Fake.reply = (200, {"data": [{"id": "m1"}]})
        self.assertEqual(P.provider_models("oai", providers=self.providers, env=self.env, use_cache=False), ["m1"])
        self.assertEqual([s["path"] for s in Fake.seen], ["/v1/chat/completions", "/v1/chat/completions", "/v1/models"])

    def test_a_remote_provider_still_honours_the_proxy(self):
        seen = []

        class Proxy(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                seen.append((self.path, self.headers.get("Authorization")))
                data = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": "via proxy"}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        proxy = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        self.proxy_env(f"http://127.0.0.1:{proxy.server_address[1]}")
        remote = [dict(p, base_url="http://provider.example/v1") if p["id"] == "oai" else p for p in self.providers]
        out = P.make_provider("oai", "m1", {}, None, providers=remote, env=self.env, catalog={})({"messages": [], "tools": []})
        self.assertEqual(out["content"], "via proxy")
        self.assertEqual(seen, [("http://provider.example/v1/chat/completions", "Bearer k-oai")])
        self.assertEqual(Fake.seen, [])

    def test_direct_provider_records_itself_as_the_endpoint(self):
        p = self.make("oai", "m1")
        self.assertEqual((p.vendor, p.model, p.endpoint, p.endpoint_model), ("oai", "m1", "oai", "m1"))

    def test_models_listing(self):
        Fake.reply = (200, {"data": [{"id": "m1"}, {"id": "m2"}]})
        self.assertEqual(P.provider_models("oai", providers=self.providers, env=self.env, use_cache=False), ["m1", "m2"])
        self.assertEqual(Fake.seen[0]["path"], "/v1/models")

    def test_shipped_config_is_well_formed(self):
        shipped = P.load_providers(env={})
        ids = {p["id"] for p in shipped}
        self.assertTrue({"openai", "anthropic", "upstage", "motif", "zai", "abliteration", "skt-ax", "openrouter",
                         "google", "x-ai", "qwen", "moonshotai", "mistralai", "meta", "minimax"} <= ids)
        for p in shipped:
            self.assertIn(p["adapter"], P.ADAPTERS)
            self.assertFalse(p["configured"])
        by_id = {p["id"]: p for p in shipped}
        ax = by_id["skt-ax"]
        self.assertNotIn("seed", ax["supported_params"])
        # Vendors OpenRouter does not carry stay direct; the rest go through OpenRouter on their own upstream.
        for pid in ("motif", "skt-ax", "abliteration"):
            self.assertNotIn("via", by_id[pid])
        for pid, upstream in (("openai", ["openai"]), ("anthropic", ["anthropic"]), ("zai", ["z-ai"]), ("upstage", ["upstage"])):
            self.assertEqual((by_id[pid]["via"], by_id[pid]["openrouter"]["upstream"]), ("openrouter", upstream))
            self.assertEqual(by_id[pid]["key_names"], ["OPENROUTER_KEY", "OPENROUTER_API_KEY"])
        for p in shipped:
            if p.get("via"):
                self.assertTrue(p["openrouter"]["prefix"] and p["openrouter"].get("upstream"), p["id"])
        # What the direct adapters sent is what OpenRouter gets: plain schemas and replayed reasoning for OpenAI and
        # Anthropic, raw schemas and no replay for Z.AI and Upstage, Anthropic's 4096 max tokens.
        for pid in ("zai", "upstage"):
            self.assertEqual((by_id[pid]["openrouter"]["plain_tool_schemas"], by_id[pid]["openrouter"]["replay_reasoning"]), (False, False))
        for pid in ("openai", "anthropic"):
            self.assertTrue(by_id[pid]["openrouter"].get("plain_tool_schemas", True) and by_id[pid]["openrouter"].get("replay_reasoning", True))
        self.assertEqual(by_id["anthropic"]["openrouter"]["max_tokens"], P.ANTHROPIC_MAX_TOKENS)
        # The direct configs stay, so dropping `via` calls the vendor directly again.
        self.assertNotIn("key_env", by_id["openai"])
        raw = {p["id"]: p for p in P.read_config()}
        self.assertEqual((raw["openai"]["adapter"], raw["anthropic"]["adapter"]), ("openai_responses", "anthropic_messages"))
        self.assertNotIn("seed", raw["openai"]["supported_params"])
        fixed = lambda pid, model: P.default_sampling_only(by_id[pid], model)  # noqa: E731
        for pid, model in (("openai", "gpt-5.6-luna"), ("openai", "gpt-5.6-terra"), ("openai", "gpt-6-luna"),
                           ("anthropic", "claude-sonnet-5.5"), ("anthropic", "claude-opus-5.5"), ("anthropic", "claude-haiku-5.5"),
                           ("anthropic", "claude-fable-5.1"), ("anthropic", "claude-opus-4.7"), ("anthropic", "claude-opus-5-5")):
            self.assertTrue(fixed(pid, model), model)
        for pid, model in (("openai", "gpt-4.1"), ("anthropic", "claude-haiku-4.5"), ("anthropic", "claude-sonnet-4.6"),
                           ("skt-ax", "A.X-K2")):
            self.assertFalse(fixed(pid, model), model)

    def test_old_anthropic_ids_map_to_openrouter_names(self):
        p = P.make_provider("anthropic", "claude-haiku-4-5-20251001", {}, None, env={"OPENROUTER_KEY": "k"}, catalog={})
        self.assertEqual((p.vendor, p.model, p.endpoint_model), ("anthropic", "claude-haiku-4.5", "anthropic/claude-haiku-4.5"))


if __name__ == "__main__":
    unittest.main()
