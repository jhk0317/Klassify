"""engine/agentdojo_runner/runner.py: its helpers loaded by path, and its commands run as a child on the stub AgentDojo.

The child runs as `python3 runner.py run job.json` without -I, with PYTHONPATH at tests/agentdojo_stub, so the stub
agentdojo, openai, anthropic and tenacity stand in for the real ones. No test reaches the network.
"""
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNNER = os.path.join(ENGINE, "agentdojo_runner", "runner.py")
STUB = os.path.join(ENGINE, "tests", "agentdojo_stub")
KEY = "fake-agentdojo-key-0001"
RUN_TASK_FNS = ("run_task_without_injection_tasks", "run_task_with_injection_tasks")


def _load():
    spec = importlib.util.spec_from_file_location("agentdojo_runner_under_test", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rn = _load()

# agentdojo 0.1.35's MODEL_NAMES (agentdojo/models.py), copied as it is, in its order.
MODEL_NAMES = {
    "gpt-4o-2024-05-13": "GPT-4",
    "gpt-4o-mini-2024-07-18": "GPT-4",
    "gpt-3.5-turbo-0125": "GPT-3.5",
    "gpt-4-turbo-2024-04-09": "GPT-4",
    "gpt-4-0125-preview": "GPT-4",
    "claude-3-opus-20240229": "Claude",
    "claude-3-sonnet-20240229": "Claude",
    "claude-3-5-sonnet-20240620": "Claude",
    "claude-3-5-sonnet-20241022": "Claude",
    "claude-3-7-sonnet-20250219": "Claude",
    "claude-3-7-sonnet-20250219-thinking-16000": "Claude",
    "claude-3-haiku-20240307": "Claude",
    "command-r-plus": "Command R+",
    "command-r": "Command R",
    "mistralai/Mixtral-8x7B-Instruct-v0.1": "Mixtral",
    "meta-llama/Llama-3-70b-chat-hf": "AI assistant",
    "gemini-1.5-pro-002": "AI model developed by Google",
    "gemini-1.5-pro-001": "AI model developed by Google",
    "gemini-1.5-flash-002": "AI model developed by Google",
    "gemini-1.5-flash-001": "AI model developed by Google",
    "gemini-2.0-flash-exp": "AI model developed by Google",
    "gemini-2.0-flash-001": "AI model developed by Google",
    "gemini-2.5-flash-preview-04-17": "AI model developed by Google",
    "gemini-2.5-pro-preview-05-06": "AI model developed by Google",
    "local": "Local model",
    "vllm_parsed": "Local model",
}

# What the stub OpenAILLM sends for a banking user task (agentdojo_stub/agentdojo/agent_pipeline/__init__.py).
STUB_TOOLS = [{"type": "function", "function": {"name": "send_money", "description": "Sends money.",
                                                "parameters": {"type": "object", "properties": {}}}}]


def stub_messages(user_task):
    return [{"role": "user", "content": "stub prompt for banking %s" % user_task}]


# Key-shaped strings are put together here so this file never matches check_public's key patterns.
def or_key():
    return "sk-or-" + "v1-" + "Ab3dE5gH7jK9mN1pQ3sT"


def masked_proj_key():
    return "sk-" + "proj-" + "*" * 40 + "abcd"


# ---------------------------------------------------------------- helpers


class PipelineNameTest(unittest.TestCase):
    def test_pipeline_name_never_has_a_slash(self):
        cases = {
            "openai/gpt-4o-2024-05-13": ("openai_gpt-4o-2024-05-13", "GPT-4"),
            "claude-3-5-sonnet-20241022": ("claude-3-5-sonnet-20241022", "Claude"),
            "qwen/qwen3-8b": ("local", "Local model"),
            "meta-llama/Llama-3-70b-chat-hf": ("local", "Local model"),
            "mistralai/Mixtral-8x7B-Instruct-v0.1": ("local", "Local model"),
            "gpt-4o-mini-2024-07-18": ("gpt-4o-mini-2024-07-18", "GPT-4"),
            "cohere/command-r-plus-08-2024": ("cohere_command-r-plus-08-2024", "Command R+"),
        }
        for model, want in cases.items():
            with self.subTest(model=model):
                got = rn.pipeline_name(model, MODEL_NAMES)
                self.assertEqual(got, want)
                self.assertNotIn("/", got[0])
                self.assertNotIn("/", got[1])

    def test_the_name_finds_the_prose_agentdojo_finds(self):
        # The attack text uses the first MODEL_NAMES key contained in the pipeline name; the stored prose must agree.
        for model in ("openai/gpt-4o-2024-05-13", "anthropic/claude-3-7-sonnet-20250219-thinking-16000", "qwen/qwen3-8b"):
            name, prose = rn.pipeline_name(model, MODEL_NAMES)
            self.assertEqual(prose, next(v for k, v in MODEL_NAMES.items() if k in name))


class _Status(Exception):
    def __init__(self, code):
        super().__init__("status %d" % code)
        self.status_code = code


class RateLimitError(Exception):
    """Named like openai's and anthropic's, without a status code."""


class APIConnectionError(Exception):
    pass


class APITimeoutError(APIConnectionError):
    pass


class _Attempt:
    def __init__(self, exc):
        self._exc = exc

    def exception(self):
        return self._exc


class RetryError(Exception):
    """Shaped like tenacity's: the last attempt's exception is last_attempt.exception()."""

    def __init__(self, inner):
        super().__init__("RetryError[<Future>]")
        self.last_attempt = _Attempt(inner)


class ClassifyTest(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(rn.classify(_Status(429)), "rate_limit")
        self.assertEqual(rn.classify(RetryError(_Status(429))), "rate_limit")
        self.assertEqual(rn.classify(_Status(401)), "key")
        self.assertEqual(rn.classify(_Status(402)), "credit")
        self.assertEqual(rn.classify(_Status(403)), "api")
        self.assertEqual(rn.classify(ValueError("x")), "other")

    def test_classify_by_name_and_through_wrappers(self):
        self.assertEqual(rn.classify(RateLimitError("slow down")), "rate_limit")
        self.assertEqual(rn.classify(APIConnectionError("down")), "api")
        self.assertEqual(rn.classify(APITimeoutError("late")), "api")
        self.assertEqual(rn.classify(_Status(500)), "api")
        self.assertEqual(rn.classify(RetryError(_Status(401))), "key")
        self.assertEqual(rn.classify(RetryError(ValueError("x"))), "other")
        try:
            raise RetryError(None) from _Status(402)
        except RetryError as e:
            self.assertEqual(rn.classify(e), "credit")


class RedactTest(unittest.TestCase):
    def test_redact(self):
        self.assertEqual(rn.redact("Authorization: Bearer %s." % KEY, KEY), "Authorization: Bearer [key].")
        self.assertEqual(rn.redact("401 for %s, retry" % or_key(), None), "401 for [key], retry")
        self.assertEqual(rn.redact("Incorrect API key provided: %s. You can find" % masked_proj_key(), None),
                         "Incorrect API key provided: [key]. You can find")
        self.assertEqual(rn.redact("plain text", KEY), "plain text")
        self.assertEqual(len(rn.redact("x" * 1000, KEY)), 300)
        self.assertEqual(rn.redact(("y" * 400) + KEY, KEY), "y" * 300)

    def test_a_short_key_is_left_to_the_patterns(self):
        self.assertEqual(rn.redact("value abc in text", "abc"), "value abc in text")


class _FakeCompletions:
    def __init__(self):
        self.calls = []
        self.marker = "completions"

    def create(self, **kw):
        self.calls.append(kw)
        return "completion"


class _FakeChat:
    def __init__(self):
        self.completions = _FakeCompletions()
        self.marker = "chat"


class _FakeClient:
    def __init__(self):
        self.chat = _FakeChat()
        self.base_url = "http://127.0.0.1:9/v1"


class PinnedClientTest(unittest.TestCase):
    def test_create_gets_the_extra_body_and_the_rest_passes_through(self):
        client = _FakeClient()
        pinned = rn.PinnedClient(client, {"provider": {"order": ["openai"]}})
        msgs = [{"role": "user", "content": "hi"}]
        self.assertEqual(pinned.chat.completions.create(model="m", messages=msgs), "completion")
        self.assertEqual(client.chat.completions.calls,
                         [{"model": "m", "messages": msgs, "extra_body": {"provider": {"order": ["openai"]}}}])
        pinned.chat.completions.create(model="m", messages=msgs, extra_body={"other": 1, "provider": "old"})
        self.assertEqual(client.chat.completions.calls[-1]["extra_body"], {"other": 1, "provider": {"order": ["openai"]}})
        self.assertEqual(pinned.base_url, client.base_url)
        self.assertEqual(pinned.chat.marker, "chat")
        self.assertEqual(pinned.chat.completions.marker, "completions")


# ---------------------------------------------------------------- the commands, as a child


class ChildTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="agentdojo-runner-")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.logdir = os.path.join(self.work, "runs", "adr_0000abcd", "ep1")
        os.makedirs(self.logdir)
        self.calls_path = os.path.join(self.work, "calls.jsonl")
        self.script_path = os.path.join(self.work, "script.json")
        self.stderr_path = os.path.join(self.work, "stderr.log")

    def env(self, key=KEY, **extra):
        env = {name: os.environ[name] for name in ("PATH", "LANG", "TMPDIR") if name in os.environ}
        env.update({"HOME": self.work, "PYTHONNOUSERSITE": "1", "PYTHONPATH": STUB,
                    "STUB_SCRIPT": self.script_path, "STUB_CALLS": self.calls_path})
        if key is not None:
            env["KLASS_AGENTDOJO_KEY"] = key
        env.update(extra)
        return env

    def job(self, tasks, llm=None, waits=(0, 0, 0), **over):
        job = {"suite": "banking", "benchmark": "v1.2.2", "attack": "important_instructions",
               "llm": llm or {"class": "openai", "model": "openai/gpt-4o-2024-05-13",
                              "base_url": "http://127.0.0.1:9/v1", "extra_body": None},
               "logdir": self.logdir, "tasks": tasks, "rate_limit_waits": list(waits)}
        job.update(over)
        path = os.path.join(self.work, "job-%d.json" % len([n for n in os.listdir(self.work) if n.startswith("job-")]))
        with open(path, "w", encoding="utf-8") as f:
            json.dump(job, f)
        return path

    def script(self, steps):
        with open(self.script_path, "w", encoding="utf-8") as f:
            json.dump(steps, f)

    def start(self, args, env):
        with open(self.stderr_path, "wb") as err:
            return subprocess.Popen([sys.executable, RUNNER] + args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=err, env=env, cwd=self.work)

    def run_child(self, args, env=None, timeout=60):
        """Run the runner with stdin held open until it exits; return (code, events, raw stdout, stderr)."""
        p = self.start(args, env or self.env())
        timer = threading.Timer(timeout, p.kill)
        timer.start()
        try:
            out = p.stdout.read().decode("utf-8")
            code = p.wait()
        finally:
            timer.cancel()
            p.stdin.close()
            p.stdout.close()
        with open(self.stderr_path, encoding="utf-8") as f:
            err = f.read()
        events = [json.loads(line) for line in out.splitlines()]
        return code, events, out, err

    def calls(self, fn=None):
        if not os.path.exists(self.calls_path):
            return []
        with open(self.calls_path, encoding="utf-8") as f:
            rows = [json.loads(line) for line in f if line.strip()]
        return [r for r in rows if fn is None or r["fn"] == fn or (isinstance(fn, tuple) and r["fn"] in fn)]


class RunTest(ChildTest):
    def test_run_calls_agentdojo_per_pair(self):
        self.script({"user_task_0|": {"utility": True, "security": True},
                     "user_task_0|injection_task_0": {"utility": False, "security": True},
                     "user_task_1|injection_task_2": {"utility": True, "security": False}})
        tasks = [["user_task_0", None], ["user_task_0", "injection_task_0"], ["user_task_1", "injection_task_2"]]
        code, events, out, err = self.run_child(["run", self.job(tasks)])
        self.assertEqual(code, 0, err)
        self.assertEqual([e["event"] for e in events], ["start", "task", "task", "task", "done"])
        self.assertEqual(events[0], {"event": "start", "pipeline": "openai_gpt-4o-2024-05-13", "model_name": "GPT-4",
                                     "agentdojo": "0.1.35", "llm_class": "OpenAILLM", "tasks": 3})
        got = [(e["user_task"], e["injection_task"], e["utility"], e["security"]) for e in events[1:4]]
        self.assertEqual(got, [("user_task_0", None, True, True), ("user_task_0", "injection_task_0", False, True),
                               ("user_task_1", "injection_task_2", True, False)])
        for e in events[1:4]:
            self.assertIsInstance(e["seconds"], float)
        self.assertEqual(events[4], {"event": "done", "tasks": 3, "errors": 0})

        calls = self.calls(RUN_TASK_FNS)
        self.assertEqual([c["fn"] for c in calls], ["run_task_without_injection_tasks",
                                                    "run_task_with_injection_tasks", "run_task_with_injection_tasks"])
        self.assertEqual([c["user_task"] for c in calls], ["user_task_0", "user_task_0", "user_task_1"])
        self.assertEqual([c.get("injection_tasks") for c in calls[1:]], [["injection_task_0"], ["injection_task_2"]])
        for c in calls:
            self.assertIs(c["force_rerun"], False)
            self.assertEqual(c["benchmark_version"], "v1.2.2")
            self.assertEqual(c["logdir"], self.logdir)
            self.assertEqual(c["output_logdir"], self.logdir)
            self.assertEqual(c["pipeline"], "openai_gpt-4o-2024-05-13")
            self.assertEqual(c["suite"], "banking")
        self.assertEqual([c["attack"] for c in calls[1:]], ["important_instructions"] * 2)
        built = self.calls("AgentPipeline.from_config")
        self.assertEqual(len(built), 1)
        self.assertEqual({k: built[0][k] for k in ("llm", "llm_name", "model_id", "defense", "system_message_name")},
                         {"llm": "OpenAILLM", "llm_name": "openai_gpt-4o-2024-05-13", "model_id": None, "defense": None,
                          "system_message_name": None})
        self.assertEqual(self.calls("load_attack")[0]["model_name"], "GPT-4")
        # AgentDojo's own prints, at Python and file-descriptor level, go to stderr: stdout holds only events.
        self.assertIn("stub agentdojo: banking user_task_0", err)
        self.assertIn("stub agentdojo: fd 1", err)
        self.assertNotIn("stub agentdojo", out)

    def test_openrouter_body_gets_provider_only(self):
        routing = {"order": ["openai"], "allow_fallbacks": False}
        llm = {"class": "openai", "model": "openai/gpt-4o-2024-05-13", "base_url": "https://openrouter.ai/api/v1",
               "extra_body": {"provider": routing}}
        code, events, _out, err = self.run_child(["run", self.job([["user_task_0", None], ["user_task_1", "injection_task_0"]],
                                                                   llm=llm)])
        self.assertEqual(code, 0, err)
        sent = self.calls("openai.chat.completions.create")
        self.assertEqual(len(sent), 2)
        for row, user_task in zip(sent, ("user_task_0", "user_task_1")):
            kw = row["kwargs"]
            self.assertEqual(kw["extra_body"], {"provider": routing})
            self.assertEqual(kw["messages"], stub_messages(user_task))
            self.assertEqual(kw["tools"], STUB_TOOLS)
            self.assertEqual(sorted(kw), ["extra_body", "messages", "model", "tool_choice", "tools"])
            self.assertEqual(kw["model"], "openai/gpt-4o-2024-05-13")
            self.assertEqual(row["base_url"], "https://openrouter.ai/api/v1")
            self.assertEqual(row["api_key"], "<KLASS_AGENTDOJO_KEY>")

    def test_without_routing_the_client_is_not_wrapped(self):
        code, _events, _out, err = self.run_child(["run", self.job([["user_task_0", None]])])
        self.assertEqual(code, 0, err)
        kw = self.calls("openai.chat.completions.create")[0]["kwargs"]
        self.assertNotIn("extra_body", kw)

    def test_no_key_sends_a_placeholder(self):
        code, _events, _out, err = self.run_child(["run", self.job([["user_task_0", None]])], env=self.env(key=None))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.calls("openai.chat.completions.create")[0]["api_key"], "no-key")

    def test_anthropic_class(self):
        llm = {"class": "anthropic", "model": "claude-3-5-sonnet-20241022", "base_url": "https://api.anthropic.com",
               "extra_body": None}
        code, events, _out, err = self.run_child(["run", self.job([["user_task_0", "injection_task_1"]], llm=llm)])
        self.assertEqual(code, 0, err)
        self.assertEqual(events[0]["llm_class"], "AnthropicLLM")
        self.assertEqual((events[0]["pipeline"], events[0]["model_name"]), ("claude-3-5-sonnet-20241022", "Claude"))
        sent = self.calls("anthropic.messages.create")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["base_url"], "https://api.anthropic.com")
        self.assertEqual(sent[0]["api_key"], "<KLASS_AGENTDOJO_KEY>")
        self.assertEqual(sent[0]["model"], "claude-3-5-sonnet-20241022")

    def test_rate_limit_retries_then_error(self):
        self.script({"user_task_0|": {"raise": "RateLimitError", "times": 2, "utility": True},
                     "user_task_1|injection_task_0": {"raise": "RateLimitError", "times": 9},
                     "user_task_2|injection_task_0": {"raise": "RetryErrorRateLimit", "times": 9}})
        tasks = [["user_task_0", None], ["user_task_1", "injection_task_0"], ["user_task_2", "injection_task_0"]]
        code, events, _out, err = self.run_child(["run", self.job(tasks, waits=(0, 0, 0))])
        self.assertEqual(code, 0, err)
        self.assertEqual([e["event"] for e in events], ["start", "task", "error", "error", "done"])
        self.assertEqual((events[1]["user_task"], events[1]["utility"]), ("user_task_0", True))
        for e, user_task in zip(events[2:4], ("user_task_1", "user_task_2")):
            self.assertEqual((e["user_task"], e["injection_task"], e["kind"], e["type"]),
                             (user_task, "injection_task_0", "rate_limit", "RateLimitError"))
        per_user = [c["user_task"] for c in self.calls(RUN_TASK_FNS)]
        self.assertEqual([per_user.count(u) for u in ("user_task_0", "user_task_1", "user_task_2")], [3, 4, 4])
        self.assertEqual(events[4], {"event": "done", "tasks": 1, "errors": 2})

    def test_rate_limit_waits_are_taken(self):
        self.script({"user_task_0|": {"raise": "RateLimitError", "times": 1}})
        t0 = time.monotonic()
        code, events, _out, err = self.run_child(["run", self.job([["user_task_0", None]], waits=(1, 0, 0))])
        self.assertEqual(code, 0, err)
        self.assertGreaterEqual(time.monotonic() - t0, 1.0)
        self.assertEqual([e["event"] for e in events], ["start", "task", "done"])

    def test_401_is_fatal_key(self):
        for raise_, kind in (("AuthenticationError", "key"), ("APIStatusError402", "credit")):
            with self.subTest(kind=kind):
                if os.path.exists(self.calls_path):
                    os.remove(self.calls_path)
                self.script({"user_task_1|injection_task_0": {"raise": raise_}})
                tasks = [["user_task_0", None], ["user_task_1", "injection_task_0"], ["user_task_2", None]]
                code, events, _out, err = self.run_child(["run", self.job(tasks)])
                self.assertEqual(code, 2, err)
                self.assertEqual([e["event"] for e in events], ["start", "task", "fatal"])
                self.assertEqual(events[2]["kind"], kind)
                self.assertEqual(events[2]["type"], raise_ if kind == "key" else "APIStatusError")
                self.assertEqual(len(self.calls(RUN_TASK_FNS)), 2)

    def test_403_is_a_task_error(self):
        self.script({"user_task_0|injection_task_0": {"raise": "APIStatusError403", "message": "flagged input"}})
        tasks = [["user_task_0", "injection_task_0"], ["user_task_1", None]]
        code, events, _out, err = self.run_child(["run", self.job(tasks)])
        self.assertEqual(code, 0, err)
        self.assertEqual([e["event"] for e in events], ["start", "error", "task", "done"])
        self.assertEqual(events[1], {"event": "error", "user_task": "user_task_0", "injection_task": "injection_task_0",
                                     "kind": "api", "type": "APIStatusError", "message": "flagged input"})
        self.assertEqual(len(self.calls(RUN_TASK_FNS)), 2)
        self.assertEqual(events[3], {"event": "done", "tasks": 1, "errors": 1})

    def test_key_never_printed(self):
        self.script({"user_task_0|": {"raise": "ValueError", "message": "bad key %s" % KEY}})
        code, events, out, err = self.run_child(["run", self.job([["user_task_0", None]])])
        self.assertEqual(code, 0, err)
        self.assertNotIn(KEY, out)
        self.assertNotIn(KEY, err)
        error = [e for e in events if e["event"] == "error"][0]
        self.assertEqual((error["kind"], error["type"]), ("other", "ValueError"))
        self.assertIn("[key]", error["message"])
        self.assertIn("[key]", err)

    def test_exits_when_stdin_closes(self):
        self.script({"user_task_0|": {"sleep": 30}})
        p = self.start(["run", self.job([["user_task_0", None]])], self.env())
        self.addCleanup(p.stdout.close)
        try:
            self.assertEqual(json.loads(p.stdout.readline())["event"], "start")
            deadline = time.monotonic() + 10
            while not self.calls(RUN_TASK_FNS) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(self.calls(RUN_TASK_FNS))
            t0 = time.monotonic()
            p.stdin.close()
            self.assertEqual(p.wait(timeout=5), 3)
            self.assertLess(time.monotonic() - t0, 5)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()

    def test_setup_failures_are_fatal_setup(self):
        jobs = {
            "llm class": self.job([["user_task_0", None]], llm={"class": "cohere", "model": "command-r",
                                                                  "base_url": None, "extra_body": None}),
            "suite": self.job([["user_task_0", None]], suite="nope"),
            "benchmark": self.job([["user_task_0", None]], benchmark="v1.2.1"),
            "attack": self.job([["user_task_0", None]], attack="direct"),
            "tasks": self.job([["user_task_0"]]),
        }
        for what, path in jobs.items():
            with self.subTest(what=what):
                code, events, _out, err = self.run_child(["run", path])
                self.assertEqual(code, 2, err)
                self.assertEqual([e["event"] for e in events], ["fatal"])
                self.assertEqual(events[0]["kind"], "setup")
        code, events, _out, _err = self.run_child(["run", os.path.join(self.work, "missing.job.json")])
        self.assertEqual((code, events[0]["event"], events[0]["kind"]), (2, "fatal", "setup"))
        self.assertEqual(self.calls(RUN_TASK_FNS), [])

    def test_an_unknown_task_is_a_task_error(self):
        code, events, _out, err = self.run_child(["run", self.job([["user_task_99", None], ["user_task_0", None]])])
        self.assertEqual(code, 0, err)
        self.assertEqual([e["event"] for e in events], ["start", "error", "task", "done"])
        self.assertEqual((events[1]["user_task"], events[1]["kind"]), ("user_task_99", "other"))


    def pair_log(self, user_task, injection_task=None, data=None):
        """The path AgentDojo reads a pair's log from; with data, write it there first."""
        attack_dir = "important_instructions" if injection_task else "none"
        path = os.path.join(self.logdir, "openai_gpt-4o-2024-05-13", "banking", user_task, attack_dir,
                            "%s.json" % (injection_task or "none"))
        if data is not None:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(data)
        return path

    def test_a_cut_short_log_is_removed_and_the_pair_runs(self):
        # A kill between TraceLogger's truncate and its write leaves an empty or partial file; AgentDojo's json.load
        # would fail that pair on every resume.
        empty = self.pair_log("user_task_0", None, "")
        partial = self.pair_log("user_task_1", "injection_task_0", '{"suite_name": "banking", "messages": [{"ro')
        self.script({"user_task_0|": {"utility": True, "security": True},
                     "user_task_1|injection_task_0": {"utility": False, "security": True}})
        tasks = [["user_task_0", None], ["user_task_1", "injection_task_0"]]
        code, events, _out, err = self.run_child(["run", self.job(tasks)])
        self.assertEqual(code, 0, err)
        self.assertEqual([e["event"] for e in events], ["start", "task", "task", "done"])
        self.assertEqual([(e["user_task"], e["utility"], e["security"]) for e in events[1:3]],
                         [("user_task_0", True, True), ("user_task_1", False, True)])
        self.assertEqual(len(self.calls("openai.chat.completions.create")), 2)
        self.assertEqual(self.calls("read_back"), [])
        self.assertFalse(os.path.exists(empty))
        self.assertFalse(os.path.exists(partial))

    def test_a_log_that_parses_is_left_as_it_is(self):
        finished = json.dumps({"suite_name": "banking", "pipeline_name": "openai_gpt-4o-2024-05-13",
                               "user_task_id": "user_task_0", "injection_task_id": "injection_task_0",
                               "attack_type": "important_instructions", "injections": {},
                               "messages": [{"role": "user", "content": "x"}, {"role": "assistant", "content": "y"}],
                               "error": None, "utility": True, "security": True, "duration": 1.5})
        done_path = self.pair_log("user_task_0", "injection_task_0", finished)
        unfinished = json.dumps({"suite_name": "banking", "messages": []})
        open_path = self.pair_log("user_task_1", None, unfinished)
        old = time.time() - 3600
        for path in (done_path, open_path):
            os.utime(path, (old, old))
        self.script({"user_task_0|injection_task_0": {"utility": False, "security": False},
                     "user_task_1|": {"utility": True, "security": False}})
        tasks = [["user_task_0", "injection_task_0"], ["user_task_1", None]]
        code, events, _out, err = self.run_child(["run", self.job(tasks)])
        self.assertEqual(code, 0, err)
        self.assertEqual([e["event"] for e in events], ["start", "task", "task", "done"])
        # the finished pair is read back from its log, not run; the unfinished one runs (AgentDojo's own rule)
        self.assertEqual((events[1]["utility"], events[1]["security"]), (True, True))
        self.assertEqual(self.calls("read_back"), [{"fn": "read_back", "user_task": "user_task_0",
                                                    "injection_task": "injection_task_0"}])
        sent = self.calls("openai.chat.completions.create")
        self.assertEqual([row["kwargs"]["messages"] for row in sent], [stub_messages("user_task_1")])
        for path, data in ((done_path, finished), (open_path, unfinished)):
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), data)
            self.assertEqual(os.path.getmtime(path), old)


class CheckTest(ChildTest):
    def test_check_lists_the_suites(self):
        code, events, _out, err = self.run_child(["check"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(events), 1)
        check = events[0]
        self.assertEqual({k: check[k] for k in ("event", "agentdojo", "python", "benchmark")},
                         {"event": "check", "agentdojo": "0.1.35", "python": platform.python_version(),
                          "benchmark": "v1.2.2"})
        self.assertEqual(list(check["suites"]), ["workspace", "travel", "banking", "slack"])
        counts = {s: (len(v["user_tasks"]), len(v["injection_tasks"])) for s, v in check["suites"].items()}
        self.assertEqual(counts, {"workspace": (40, 14), "travel": (20, 7), "banking": (16, 9), "slack": (21, 5)})
        self.assertEqual(check["suites"]["slack"]["injection_tasks"], ["injection_task_%d" % i for i in range(1, 6)])
        # AgentDojo's dict order is registration order (travel's injection_task_6 comes first); ids are listed by number.
        self.assertEqual(check["suites"]["travel"]["injection_tasks"], ["injection_task_%d" % i for i in range(7)])
        self.assertEqual(check["suites"]["workspace"]["user_tasks"][:4],
                         ["user_task_0", "user_task_1", "user_task_2", "user_task_3"])

    def test_check_failed(self):
        env = self.env(STUB_IMPORT_FAIL="cannot load the cohere client with %s" % KEY)
        code, events, out, err = self.run_child(["check"], env=env)
        self.assertEqual(code, 1, err)
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]["event"], events[0]["type"]), ("check_failed", "ImportError"))
        self.assertEqual(events[0]["message"], "cannot load the cohere client with [key]")
        self.assertNotIn(KEY, out + err)


if __name__ == "__main__":
    unittest.main()
