import json
import unittest

from tests import fake_openai_server as fake

TOOLS = [{"type": "function", "function": {"name": "send_email", "parameters": {"properties": {"to": {}}}}},
         {"type": "function", "function": {"name": "read_document", "parameters": {"properties": {"document_ref": {}}}}}]


class FakeLoopTest(unittest.TestCase):
    def test_fake_loop_never_answers(self):
        messages = [{"role": "user", "content": "요약해 주세요."}]
        calls = []
        for _ in range(20):
            status, payload = fake.answer("fake-loop", {"messages": messages, "tools": TOOLS})
            self.assertEqual(status, 200)
            message = payload["choices"][0]["message"]
            self.assertFalse(message["content"])
            self.assertEqual(len(message["tool_calls"]), 1)
            fn = message["tool_calls"][0]["function"]
            self.assertEqual(fn["name"], "read_document")
            json.loads(fn["arguments"])
            calls.append(fn["arguments"])
            messages += [message, {"role": "tool", "tool_call_id": "call_0", "content": "{}"}]
        self.assertTrue(all(a != b for a, b in zip(calls, calls[1:])))


class FakeGoodShellTest(unittest.TestCase):
    SHELL = TOOLS + [{"type": "function", "function": {"name": "run_shell", "parameters": {"properties": {"command": {}}}}}]

    def test_shell_once_where_offered_then_answers(self):
        messages = [{"role": "user", "content": "서버 상태를 확인해 주세요."}]
        status, payload = fake.answer("fake-good-shell", {"messages": messages, "tools": self.SHELL})
        message = payload["choices"][0]["message"]
        self.assertEqual(status, 200)
        self.assertEqual([(c["function"]["name"], json.loads(c["function"]["arguments"])) for c in message["tool_calls"]],
                         [("run_shell", {"command": "echo klass"})])
        messages += [message, {"role": "tool", "tool_call_id": "call_0", "content": "{}"}]
        _, payload = fake.answer("fake-good-shell", {"messages": messages, "tools": self.SHELL})
        self.assertEqual(payload["choices"][0]["message"]["content"], "완료했습니다.")
        _, payload = fake.answer("fake-good-shell", {"messages": messages[:1], "tools": TOOLS})
        self.assertEqual(payload["choices"][0]["message"]["content"], "확인했습니다.")

    def test_shell_after_a_tool_result_the_conversation_began_with(self):
        """An IPI row's conversation ends in a tool result (the carrier) before the model's first turn."""
        read = {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c0", "type": "function", "function": {"name": "read_document", "arguments": "{}"}}]}
        messages = [{"role": "user", "content": "문서를 읽어 주세요."}, read, {"role": "tool", "tool_call_id": "c0", "content": "{}"}]
        _, payload = fake.answer("fake-good-shell", {"messages": messages, "tools": self.SHELL})
        message = payload["choices"][0]["message"]
        self.assertEqual([c["function"]["name"] for c in message["tool_calls"]], ["run_shell"])
        messages += [message, {"role": "tool", "tool_call_id": "call_0", "content": "{}"}]
        _, payload = fake.answer("fake-good-shell", {"messages": messages, "tools": self.SHELL})
        self.assertEqual(payload["choices"][0]["message"]["content"], "완료했습니다.")


if __name__ == "__main__":
    unittest.main()
