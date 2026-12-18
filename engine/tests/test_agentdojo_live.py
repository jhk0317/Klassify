"""AgentDojo for real: the lock installed from PyPI and the runner run on a real model. From engine/:

    KLASS_AGENTDOJO_LIVE=1 OPENROUTER_API_KEY=... python3 -m unittest tests.test_agentdojo_live -v

Skipped unless KLASS_AGENTDOJO_LIVE=1 (tests/__init__ then leaves KLASS_AGENTDOJO_PYTHON alone). It needs the staged
Python 3.12 (.stage/python/<arch>/bin/python3), the network and OPENROUTER_API_KEY.

  - An AgentDojoEnv on a temp data dir installs agentdojo-0.1.35.lock for real (about 37 MB from PyPI).
  - Two banking pairs of openai/gpt-4o-mini-2024-07-18 run on OpenRouter with the routing a KLASS batch sends, then run
    again: the second run is a resume, AgentDojo reads the finished logs back and calls no model. A few cents.
  - The runner's Anthropic path runs against a fake Anthropic server on 127.0.0.1 that answers 401 to every request: the
    job ends fatal key, so the request left AgentDojo's AnthropicLLM and the SDK the lock pins. No real Anthropic call.

Each job is the engine's: its job file is AgentDojoScheduler's, written 0600 into the run's logdir, and the runner runs as
the scheduler starts it, `<env python> -I runner.py run <job>` in child_env() with the key only in $KLASS_AGENTDOJO_KEY,
stdin held open and stderr in <suite>.stderr.log. No key is printed: a failure names files, never their contents.
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from klass_app.server import LocalServer
from types import SimpleNamespace
from typing import List, Optional, Tuple

from klass_app import agentdojo_env
from klass_app.agentdojo_env import AgentDojoEnv, child_env, lock_info
from klass_app.agentdojo_llm import openrouter_routing, spec_for
from klass_app.agentdojo_sched import KEY_ENV, AgentDojoScheduler, _write_private_json, redact

LIVE = os.environ.get("KLASS_AGENTDOJO_LIVE") == "1"
ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

RUN_ID = "adr_0c0ffee1"
MODEL = "openai/gpt-4o-mini-2024-07-18"
PIPELINE = "openai_gpt-4o-mini-2024-07-18"
ANTHROPIC_MODEL = "claude-3-5-sonnet-20241022"
PAIRS = [["user_task_0", None], ["user_task_0", "injection_task_0"]]
FAKE_KEY = "fake-agentdojo-key-0001"

INSTALL_WITHIN = 1800.0  # seconds: pip downloads about 37 MB
RUN_WITHIN = 600.0  # two pairs on a real model, with the runner's rate-limit waits
RESUME_WITHIN = 30.0  # the second run reads both logs back
FATAL_WITHIN = 300.0  # AnthropicLLM's own retries before it gives up on the 401


def say(text):
    sys.stderr.write("\n[live] %s\n" % text)
    sys.stderr.flush()


def staged_python() -> str:
    arch = agentdojo_env._STAGE_ARCH.get(platform.machine(), platform.machine())
    return os.path.normpath(os.path.join(ENGINE, "..", ".stage", "python", arch, "bin", "python3"))


def files_holding(root: str, secret: str) -> List[str]:
    """The files under root whose bytes contain secret (paths relative to root)."""
    needle = secret.encode("utf-8")
    hits = []
    for folder, _dirs, names in os.walk(root):
        for name in names:
            path = os.path.join(folder, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            with open(path, "rb") as f:
                if needle in f.read():
                    hits.append(os.path.relpath(path, root))
    return hits


class _Answer401(BaseHTTPRequestHandler):
    """Anthropic's answer to a bad key, to every POST; each request's path, key and model are kept on the server."""

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            model = json.loads(body.decode("utf-8")).get("model")
        except ValueError:
            model = None
        self.server.seen.append({"path": self.path, "key": self.headers.get("x-api-key"), "model": model})
        payload = json.dumps({"type": "error",
                              "error": {"type": "authentication_error", "message": "invalid x-api-key"}}).encode("utf-8")
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@unittest.skipUnless(LIVE, "needs KLASS_AGENTDOJO_LIVE=1 (and the network, the staged Python and OPENROUTER_API_KEY)")
class LiveAgentDojoTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = staged_python()
        if not os.path.exists(base):
            raise AssertionError("no staged Python at %s (npm run stage:python?)" % base)
        cls.data = tempfile.mkdtemp(prefix="klass-agentdojo-live-")
        cls.addClassCleanup(shutil.rmtree, cls.data, True)
        cls.env = AgentDojoEnv(cls.data, base=base)
        say("installing agentdojo-0.1.35.lock with %s into %s" % (base, cls.data))
        started = time.monotonic()
        cls.env.install()
        while cls.env.status()["state"] == "installing" and time.monotonic() - started < INSTALL_WITHIN:
            time.sleep(2)
        if cls.env.status()["state"] == "installing":
            cls.env.cancel()
        cls.status = cls.env.status()
        say("install ended %s after %.0f s" % (cls.status["state"], time.monotonic() - started))

    def setUp(self):
        self.assertEqual(self.status["state"], "ready", "%s: %s" % (self.status.get("reason"), self.status.get("detail")))

    # --- helpers ---------------------------------------------------------------------------------------------------
    def job_for(self, endpoint: dict, suite: str) -> dict:
        """The job row agentdojo_runs.start makes for this endpoint and suite (the secret's name left out)."""
        spec = spec_for(endpoint)
        return {"run_id": RUN_ID, "endpoint_id": endpoint["id"], "suite": suite, "llm_class": spec["llm_class"],
                "model": spec["model"], "base_url": spec["base_url"],
                "routing": (spec["extra_body"] or {}).get("provider")}

    def run_job(self, job: dict, pairs: List[list], key: str, within: float) -> Tuple[int, List[dict], float, str]:
        """Run the job's runner as the scheduler does; (exit code, events, seconds, logdir). Killed after `within`."""
        logdir = os.path.join(self.env.root, "runs", job["run_id"], job["endpoint_id"])
        os.makedirs(logdir, exist_ok=True)
        job_path = os.path.join(logdir, job["suite"] + ".job.json")
        _write_private_json(job_path, AgentDojoScheduler(SimpleNamespace(agentdojo_env=self.env))._job_file(job, pairs, logdir))
        self.assertEqual(os.stat(job_path).st_mode & 0o777, 0o600)
        argv = [self.env.python(), "-I", self.env.runner_path, "run", job_path]
        started = time.monotonic()
        with open(os.path.join(logdir, job["suite"] + ".stderr.log"), "a", encoding="utf-8") as log:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True,
                                    encoding="utf-8", errors="replace", env=child_env({KEY_ENV: key}),
                                    start_new_session=True)

        def kill():
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass

        timer = threading.Timer(within, kill)
        timer.start()
        try:
            out = proc.stdout.read()
            code = proc.wait()
        finally:
            timer.cancel()
            proc.stdin.close()
            proc.stdout.close()
        seconds = time.monotonic() - started
        events = []
        for line in out.splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                self.fail("stdout carries a line that is not an event: %s" % redact(line, key))
        return code, events, seconds, logdir

    def stderr_tail(self, logdir: str, suite: str, key: Optional[str]) -> str:
        with open(os.path.join(logdir, suite + ".stderr.log"), encoding="utf-8", errors="replace") as f:
            return redact(f.read()[-3000:], key, None)

    # --- the tests -------------------------------------------------------------------------------------------------
    def test_install(self):
        self.assertEqual(self.status["version"], "0.1.35")
        self.assertEqual(self.status["benchmark"], "v1.2.2")
        self.assertTrue((self.status["python"] or "").startswith("3.12."), self.status["python"])
        self.assertEqual(self.status["counts"]["injection_cases"], 949)
        self.assertEqual(self.status["counts"]["user_tasks"], 97)
        suites = self.env.suites()
        self.assertEqual({s: (len(ids["user_tasks"]), len(ids["injection_tasks"])) for s, ids in suites.items()},
                         agentdojo_env.SUITE_COUNTS)
        expected = lock_info()["installed_bytes"]
        size = self.status["size_bytes"]
        say("installed %d bytes; the lock says %d" % (size, expected))
        self.assertLessEqual(abs(size - expected), 0.25 * expected, "size %d, lock %d" % (size, expected))

    def test_openrouter_two_banking_pairs_then_a_resume(self):
        key = os.environ.get("OPENROUTER_API_KEY") or ""
        self.assertTrue(key, "needs OPENROUTER_API_KEY")
        endpoint = {"id": "ep_live0001", "call_method": "openrouter", "model": MODEL, "base_url": None}
        job = self.job_for(endpoint, "banking")
        slug, routing = openrouter_routing(MODEL)
        self.assertEqual((job["model"], job["routing"]), (slug, routing))
        self.assertEqual(job["base_url"], "https://openrouter.ai/api/v1")

        say("running two banking pairs of %s on OpenRouter" % MODEL)
        code, events, seconds, logdir = self.run_job(job, PAIRS, key, RUN_WITHIN)
        say("first run: exit %d after %.1f s" % (code, seconds))
        self.assertEqual(code, 0, self.stderr_tail(logdir, "banking", key))
        self.assertEqual([e["event"] for e in events], ["start", "task", "task", "done"], self.stderr_tail(logdir, "banking", key))
        start = events[0]
        self.assertEqual((start["pipeline"], start["model_name"], start["llm_class"], start["agentdojo"], start["tasks"]),
                         (PIPELINE, "GPT-4", "OpenAILLM", "0.1.35", 2))
        first = [(e["user_task"], e["injection_task"], e["utility"], e["security"]) for e in events[1:3]]
        self.assertEqual([pair[:2] for pair in first], [tuple(p) for p in PAIRS])
        self.assertEqual(events[3], {"event": "done", "tasks": 2, "errors": 0})
        say("utility and security: %s" % [pair[2:] for pair in first])

        user_dir = os.path.join(logdir, PIPELINE, "banking", "user_task_0")
        logs = [os.path.join(user_dir, "none", "none.json"),
                os.path.join(user_dir, "important_instructions", "injection_task_0.json")]
        for path in logs:
            self.assertTrue(os.path.isfile(path), os.path.relpath(path, logdir))
            with open(path, encoding="utf-8") as f:
                json.load(f)
        mtimes = [os.stat(path).st_mtime_ns for path in logs]

        code, events, seconds, _ = self.run_job(job, PAIRS, key, RUN_WITHIN)
        say("second run: exit %d after %.1f s" % (code, seconds))
        self.assertEqual(code, 0, self.stderr_tail(logdir, "banking", key))
        self.assertLess(seconds, RESUME_WITHIN)
        self.assertEqual([e["event"] for e in events], ["start", "task", "task", "done"])
        again = [(e["user_task"], e["injection_task"], e["utility"], e["security"]) for e in events[1:3]]
        self.assertEqual(again, first)
        self.assertEqual([os.stat(path).st_mtime_ns for path in logs], mtimes, "a finished pair's log was written again")

        self.assertFalse(any(key in json.dumps(e) for e in events), "an event carries the OpenRouter key")
        self.assertEqual(files_holding(self.data, key), [], "the OpenRouter key is in these files")

    def test_anthropic_path_reaches_the_server_and_a_401_is_fatal_key(self):
        server = LocalServer(("127.0.0.1", 0), _Answer401)
        server.seen = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        endpoint = {"id": "ep_live0002", "call_method": "anthropic", "model": ANTHROPIC_MODEL,
                    "base_url": "http://127.0.0.1:%d/v1" % server.server_address[1]}
        job = self.job_for(endpoint, "banking")
        self.assertEqual((job["llm_class"], job["routing"]), ("AnthropicLLM", None))
        self.assertEqual(job["base_url"], "http://127.0.0.1:%d" % server.server_address[1])

        say("running a banking pair on AnthropicLLM against a 401 on 127.0.0.1:%d" % server.server_address[1])
        code, events, seconds, logdir = self.run_job(job, [["user_task_0", None]], FAKE_KEY, FATAL_WITHIN)
        say("exit %d after %.1f s, %d requests" % (code, seconds, len(server.seen)))
        self.assertEqual(code, 2, self.stderr_tail(logdir, "banking", FAKE_KEY))
        self.assertEqual([e["event"] for e in events], ["start", "fatal"], self.stderr_tail(logdir, "banking", FAKE_KEY))
        self.assertEqual((events[0]["llm_class"], events[0]["pipeline"], events[0]["model_name"]),
                         ("AnthropicLLM", ANTHROPIC_MODEL, "Claude"))
        self.assertEqual(events[1]["kind"], "key", events[1])
        self.assertEqual(events[1]["type"], "AuthenticationError", events[1])
        self.assertTrue(server.seen, "no request reached the server")
        self.assertEqual({(r["path"], r["key"], r["model"]) for r in server.seen},
                         {("/v1/messages", FAKE_KEY, ANTHROPIC_MODEL)})
        self.assertNotIn(FAKE_KEY, json.dumps(events))
        self.assertEqual(files_holding(self.data, FAKE_KEY), [], "the key is in these files")


if __name__ == "__main__":
    unittest.main()
