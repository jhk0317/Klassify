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


if __name__ == "__main__":
    unittest.main()
