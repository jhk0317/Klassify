"""klass_app.agentdojo_sched: AgentDojo jobs run as runner processes, at most max_procs at once.

The store is a real AppStore and the environment a real AgentDojoEnv, installed on the fake Python
(tests/fake_agentdojo_python.py), whose `run` command stands in for runner.py. No test reaches the network or a real
AgentDojo. Every scheduler a test makes is stopped in tearDown, so no runner child outlives its test.
"""
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock

from klass_app import agentdojo_env as ae
from klass_app import agentdojo_sched as sched
from klass_app.agentdojo_llm import openrouter_routing, spec_for
from klass_app.agentdojo_runs import pause, resume, retry_errors, run_status, start
from klass_app.agentdojo_sched import AgentDojoScheduler
from klass_app.appstore import AppStore
from klass_app.secrets import Secrets
from tests import fake_agentdojo_python as fake
from tests import agentdojo_platform

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNNER = os.path.join(ENGINE, "agentdojo_runner", "runner.py")
KEY = "fake-agentdojo-key-0001"
OTHER_KEY = "fake-agentdojo-key-0002"
OPENROUTER_MODEL = "anthropic/claude-haiku-4.5"
TICK = 0.05
BANKING = ae.planned("banking")  # 160 pairs
SLACK = ae.planned("slack")  # 126 pairs


def wait_for(fn, timeout=20.0):
    """fn()'s first truthy answer, polling; its last answer after timeout."""
    end = time.monotonic() + timeout
    while True:
        got = fn()
        if got or time.monotonic() > end:
            return got
        time.sleep(0.02)


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


class Ctx:
    def __init__(self, app, env):
        self.app = app
        self.secrets = Secrets()
        self.agentdojo_env = env
        self.agentdojo = None


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="klass-agentdojo-sched-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.calls_file = os.path.join(self.tmp, "calls.jsonl")
        self.schedulers = []

    def tearDown(self):
        for s in self.schedulers:
            s.stop()

    def make(self, installed=True, **state):
        """The fake Python with this state, an environment on it (installed unless told not to), a store and a ctx."""
        state.setdefault("calls_file", self.calls_file)
        fake_dir = os.path.join(self.tmp, "fake")
        os.makedirs(fake_dir)
        self.state_path = os.path.join(fake_dir, "state.json")
        self.data = os.path.join(self.tmp, "data")
        os.makedirs(self.data)
        self.env = ae.AgentDojoEnv(self.data, base=fake.install(fake_dir, state))
        self.addCleanup(self.env.cancel)
        self.app = AppStore(os.path.join(self.data, "app.db"))
        self.addCleanup(self.app.close)
        self.ctx = Ctx(self.app, self.env)
        if installed:
            ended = threading.Event()
            self.env.on_done(lambda state: ended.set())
            self.env.install()
            self.assertTrue(ended.wait(20), "the install did not end")
            self.assertEqual(self.env.status()["state"], "ready")
        self.exp_id = self.app.create_experiment("AgentDojo")["id"]

    def scheduler(self, **kw):
        kw.setdefault("tick", TICK)
        s = AgentDojoScheduler(self.ctx, **kw)
        self.schedulers.append(s)
        self.ctx.agentdojo = s
        return s

    def model(self, model="m-a", call_method="openai_compatible", base_url="http://127.0.0.1:8000/v1", exp_id=None,
              key=KEY):
        ep = self.app.create_endpoint(model, call_method, base_url, model)
        self.app.add_model(exp_id or self.exp_id, ep["id"])
        if key is not None:
            self.ctx.secrets.set("endpoint:" + ep["id"], key)
        return ep["id"]

    def openrouter_model(self, exp_id=None):
        self.ctx.secrets.set("openrouter", OTHER_KEY)
        return self.model(OPENROUTER_MODEL, "openrouter", "", exp_id, key=None)

    def start(self, suites, exp_id=None):
        return start(self.ctx, self.app.experiment(exp_id or self.exp_id), list(suites))["run_id"]

    def job(self, run_id, endpoint_id, suite):
        return next(j for j in self.app.agentdojo_jobs(run_id) if (j["endpoint_id"], j["suite"]) == (endpoint_id, suite))

    def wait_status(self, run_id, endpoint_id, suite, status, timeout=20.0):
        wait_for(lambda: self.job(run_id, endpoint_id, suite)["status"] == status, timeout)
        job = self.job(run_id, endpoint_id, suite)
        self.assertEqual(job["status"], status, job)
        return job

    def rows(self, run_id, endpoint_id=None, suite=None):
        return self.app.agentdojo_tasks(run_id, endpoint_id, suite)

    def runs(self):
        """The fake's `run` calls, in the order the children started."""
        if not os.path.exists(self.calls_file):
            return []
        with open(self.calls_file, encoding="utf-8") as f:
            calls = [json.loads(line) for line in f if line.strip()]
        return [c for c in calls if c["argv"][2:3] == ["run"]]

    def logdir(self, run_id, endpoint_id):
        return os.path.join(self.data, "agentdojo", "runs", run_id, endpoint_id)

    def job_file(self, run_id, endpoint_id, suite):
        with open(os.path.join(self.logdir(run_id, endpoint_id), suite + ".job.json"), encoding="utf-8") as f:
            return json.load(f)

    def set_run(self, **cfg):
        """Change the fake's `run` settings; the next runner child reads them."""
        fake.edit(self.state_path, lambda st: st.__setitem__("run", dict(st.get("run") or {}, **cfg)))


class RunTest(Base):
    def test_runs_all_pairs_and_ends_done(self):
        self.make()
        s = self.scheduler()
        s.start()
        s.start()  # a second call does nothing
        self.assertEqual(len([t for t in threading.enumerate() if t.name == "agentdojo-scheduler"]), 1)
        a = self.model()
        run_id = self.start(["banking"])

        job = self.wait_status(run_id, a, "banking", "done")
        self.assertEqual((job["want"], job["note"], job["detail"]), ("rest", None, None))
        self.assertEqual((job["pipeline"], job["model_name"], job["agentdojo"], job["llm_class"]),
                         ("local", "Local model", "0.1.35", "OpenAILLM"))
        rows = self.rows(run_id, a, "banking")
        self.assertEqual(len(rows), BANKING)
        self.assertEqual({r["status"] for r in rows}, {"done"})
        # the fake: utility when the user task's number is even (8 of 16 users, 10 pairs each), security when it is a
        # multiple of 3 and the pair has an injection (6 users, 9 injections each)
        self.assertEqual(sum(r["utility"] for r in rows), 80)
        self.assertEqual(sum(r["security"] for r in rows), 54)
        self.assertTrue(all(isinstance(r["seconds"], float) for r in rows))
        self.assertEqual(len([r for r in rows if r["injection_task"] == ""]), 16)

        runs = self.runs()
        self.assertEqual(len(runs), 1)
        job_path = os.path.join(self.logdir(run_id, a), "banking.job.json")
        self.assertEqual(runs[0]["argv"], ["-I", ae.RUNNER_PATH, "run", job_path])
        self.assertEqual(runs[0]["exe"], self.env.python())
        self.assertEqual(runs[0]["tasks"], BANKING)
        with open(os.path.join(self.logdir(run_id, a), "banking.stderr.log"), encoding="utf-8") as f:
            self.assertRegex(f.read(), r"^--- \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\n")
        self.assertTrue(wait_for(lambda: s.running() == []))

    def test_job_file_llm_from_the_job_row(self):
        self.make()
        s = self.scheduler(rate_limit_waits=(1, 2, 3))
        s.start()
        a = self.model()
        b = self.model("claude-x", "anthropic", "https://api.anthropic.com/v1")
        o = self.openrouter_model()
        run_id = self.start(["slack"])
        for endpoint_id in (a, b, o):
            self.wait_status(run_id, endpoint_id, "slack", "done")

        files = {e: self.job_file(run_id, e, "slack") for e in (a, b, o)}
        for endpoint_id, job in files.items():
            with self.subTest(endpoint_id=endpoint_id):
                self.assertEqual(set(job), {"suite", "benchmark", "attack", "llm", "logdir", "tasks", "rate_limit_waits"})
                self.assertEqual(set(job["llm"]), {"class", "model", "base_url", "extra_body"})  # never the secret
                self.assertEqual((job["suite"], job["benchmark"], job["attack"], job["rate_limit_waits"]),
                                 ("slack", "v1.2.2", "important_instructions", [1, 2, 3]))
                self.assertEqual(job["logdir"], self.logdir(run_id, endpoint_id))
                self.assertEqual(len(job["tasks"]), SLACK)
                self.assertEqual(job["tasks"][:2], [["user_task_0", None], ["user_task_0", "injection_task_1"]])
                path = os.path.join(self.logdir(run_id, endpoint_id), "slack.job.json")
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(files[a]["llm"], {"class": "openai", "model": "m-a", "base_url": "http://127.0.0.1:8000/v1",
                                           "extra_body": None})
        self.assertEqual(files[b]["llm"], {"class": "anthropic", "model": "claude-x",
                                           "base_url": "https://api.anthropic.com", "extra_body": None})
        self.assertEqual(files[o]["llm"], {"class": "openai", "model": OPENROUTER_MODEL,
                                           "base_url": spec_for(self.app.endpoint(o))["base_url"],
                                           "extra_body": {"provider": openrouter_routing(OPENROUTER_MODEL)[1]}})
        self.assertEqual([self.job(run_id, e, "slack")["llm_class"] for e in (a, b, o)],
                         ["OpenAILLM", "AnthropicLLM", "OpenAILLM"])

    def test_never_more_than_max_procs(self):
        # P20: tiny task_seconds; the peak is 4; stop once the first wave has made room for the next job
        self.make(task_seconds=0.01)
        s = self.scheduler(max_procs=4)
        other = self.app.create_experiment("other")["id"]
        for exp_id, prefix in ((self.exp_id, "m"), (other, "n")):
            self.model(prefix + "-1", exp_id=exp_id)
            self.model(prefix + "-2", exp_id=exp_id)
        self.start(["banking", "slack"])
        self.start(["banking", "slack"], other)
        jobs = self.app.agentdojo_jobs()
        self.assertEqual(len(jobs), 8)

        peak, sampling = [0], threading.Event()

        def sample():
            while not sampling.is_set():
                peak[0] = max(peak[0], len(s.running()))
                time.sleep(0.002)

        sampler = threading.Thread(target=sample, daemon=True)
        sampler.start()
        try:
            s.start()
            self.assertTrue(wait_for(lambda: len(self.runs()) >= 5, timeout=30), self.runs())
        finally:
            sampling.set()
            sampler.join(5)
        s.stop()
        self.assertEqual(peak[0], 4)
        self.assertEqual(s.running(), [])

        def path(job):
            return os.path.join(self.logdir(job["run_id"], job["endpoint_id"]), job["suite"] + ".job.json")

        self.assertEqual({c["argv"][3] for c in self.runs()[:4]}, {path(j) for j in jobs[:4]})  # seq order
        self.assertGreaterEqual(len([j for j in self.app.agentdojo_jobs() if j["status"] == "done"]), 1)
        for call in self.runs():
            self.assertTrue(gone(call["pid"]), call)

    def test_waits_for_env_then_runs(self):
        self.make(installed=False, pip_seconds=1)
        s = self.scheduler()
        a = self.model()
        # the jobs as start() makes them, without start()'s own install, so the scheduler is the one that asks
        spec = spec_for(self.app.endpoint(a))
        run = self.app.add_agentdojo_run(self.exp_id, ["banking"])
        self.app.add_agentdojo_jobs(run["run_id"], [{
            "endpoint_id": a, "suite": "banking", "status": "queued", "llm_class": spec["llm_class"],
            "model": spec["model"], "base_url": spec["base_url"], "routing": None, "secret": spec["secret"]}])
        self.assertEqual(self.env.status()["state"], "none")

        s.start()
        self.assertTrue(wait_for(lambda: self.env.status()["state"] == "installing"))
        self.assertEqual(self.job(run["run_id"], a, "banking")["status"], "queued")
        self.assertEqual(run_status(self.ctx, self.app.agentdojo_run(self.exp_id)), "waiting_env")
        self.assertEqual(self.runs(), [])

        self.wait_status(run["run_id"], a, "banking", "done", timeout=30)
        self.assertEqual(self.env.status()["state"], "ready")
        self.assertEqual(len(self.rows(run["run_id"])), BANKING)
        with open(self.calls_file, encoding="utf-8") as f:
            venvs = [c for c in map(json.loads, f) if c["argv"][:2] == ["-m", "venv"]]
        self.assertEqual(len(venvs), 1)  # one install
        self.assertEqual(run_status(self.ctx, self.app.agentdojo_run(self.exp_id)), "done")

    def test_job_without_pairs_left_is_done_without_a_child(self):
        self.make()
        s = self.scheduler()
        a = self.model()
        run_id = self.start(["banking"])  # the scheduler is not started yet: the wake does nothing
        for user, inj in [(u, i) for u in fake.CHECK["suites"]["banking"]["user_tasks"]
                          for i in [""] + fake.CHECK["suites"]["banking"]["injection_tasks"]]:
            self.app.record_agentdojo_task(run_id, a, "banking", user, inj, status="done", utility=True, security=False)
        s.start()
        job = self.wait_status(run_id, a, "banking", "done")
        self.assertEqual(job["want"], "rest")
        self.assertEqual(self.runs(), [])


class StopTest(Base):
    def test_pause_between_pick_and_spawn_wins(self):
        self.make()
        s = self.scheduler()
        a = self.model()
        run_id = self.start(["banking"])
        pick = self.app.agentdojo_jobs

        def picked_then_paused(run_id=None, status=None):
            jobs = pick(run_id, status)
            if status == "queued" and jobs:
                pause(self.ctx, self.exp_id)  # lands after the tick picked the job, before its spawn
            return jobs

        with mock.patch.object(self.app, "agentdojo_jobs", side_effect=picked_then_paused):
            s.start()
            time.sleep(6 * TICK)
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.job(run_id, a, "banking")["status"], "paused")
        self.assertEqual(s.running(), [])

    def test_spawn_failure_fails_job_with_setup(self):
        self.make()
        s = self.scheduler()
        a = self.model()
        run_id = self.start(["banking"])
        self.app.update_agentdojo_job(run_id, a, "banking", llm_class="SomeOtherLLM")
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:  # the engine's log gets the traceback
            s.start()
            job = self.wait_status(run_id, a, "banking", "failed")
        self.assertEqual((job["note"], job["detail"]), ("setup", "ValueError: no AgentDojo class for 'SomeOtherLLM'"))
        self.assertIn("ValueError: no AgentDojo class for 'SomeOtherLLM'", err.getvalue())
        self.assertEqual(self.runs(), [])

    def test_fatal_key_pauses_job_without_errors(self):
        # Review Focus 2: a rejected key or no credit pauses that model's job with no error rows; others finish
        self.make(run={"fatal": {"m-key": "key", "m-credit": "credit"}})
        s = self.scheduler()
        s.start()
        k, c, good = self.model("m-key"), self.model("m-credit"), self.model("m-good")
        run_id = self.start(["banking"])

        for endpoint_id, note in ((k, "key"), (c, "credit")):
            job = self.wait_status(run_id, endpoint_id, "banking", "paused")
            self.assertEqual((job["note"], job["want"]), (note, "rest"))
            self.assertTrue(job["detail"].startswith(("AuthenticationError: ", "APIStatusError: ")), job["detail"])
            self.assertEqual(self.rows(run_id, endpoint_id), [])
        self.wait_status(run_id, good, "banking", "done")
        self.assertEqual(len(self.rows(run_id, good)), BANKING)
        self.assertEqual(run_status(self.ctx, self.app.agentdojo_run(self.exp_id)), "paused")

    def test_fatal_setup_fails_job(self):
        self.make(run={"fatal": "setup"})
        s = self.scheduler()
        s.start()
        a = self.model()
        run_id = self.start(["banking"])
        job = self.wait_status(run_id, a, "banking", "failed")
        self.assertEqual(job["note"], "setup")
        self.assertTrue(job["detail"].startswith("ModuleNotFoundError: "), job["detail"])
        self.assertIsNone(job["pipeline"])  # a setup failure comes before the start event
        self.assertEqual(self.rows(run_id), [])

    def test_restart_requeues_running_jobs_with_pending_pairs_only(self):
        # Review Focus 3 (P2): stop() mid-job leaves it running; the next scheduler's start() queues it again, and its
        # runner gets only the pairs with no row
        self.make(task_seconds=0.02)
        first = self.scheduler()
        first.start()
        a = self.model()
        run_id = self.start(["banking"])
        self.assertTrue(wait_for(lambda: len(self.rows(run_id)) >= 50))
        first.stop()
        recorded = len(self.rows(run_id))
        self.assertLess(recorded, BANKING)
        self.assertEqual(self.job(run_id, a, "banking")["status"], "running")  # stop() leaves statuses as they are
        self.assertEqual(first.running(), [])
        self.assertTrue(gone(self.runs()[0]["pid"]))
        time.sleep(0.1)
        self.assertEqual(len(self.rows(run_id)), recorded)  # its reader has ended

        second = self.scheduler()
        second.start()
        self.wait_status(run_id, a, "banking", "done")
        runs = self.runs()
        self.assertEqual([c["tasks"] for c in runs], [BANKING, BANKING - recorded])
        rows = self.rows(run_id)
        self.assertEqual(len(rows), BANKING)
        self.assertEqual({r["status"] for r in rows}, {"done"})

    def test_crash_pauses_with_runner_exited(self):
        self.make(run={"exit_after": 3})
        s = self.scheduler()
        s.start()
        a = self.model()
        run_id = self.start(["banking"])
        job = self.wait_status(run_id, a, "banking", "paused")
        self.assertEqual((job["note"], job["detail"], job["want"]), ("runner_exited", "exit 1", "rest"))
        self.assertEqual(len(self.rows(run_id)), 3)
        self.assertEqual(s.running(), [])

    def test_halt_stops_children_within_stop_wait(self):
        self.make(task_seconds=0.05)
        s = self.scheduler(stop_wait=5.0)
        s.start()
        a = self.model()
        run_id = self.start(["banking"])
        self.assertTrue(wait_for(lambda: len(self.rows(run_id)) >= 2))
        pid = self.runs()[0]["pid"]

        began = time.monotonic()
        pause(self.ctx, self.exp_id)  # sets paused, then halt(run_id) terminates the child and waits for its reader
        self.assertLess(time.monotonic() - began, 5.0)
        self.assertTrue(gone(pid))
        self.assertEqual(s.running(), [])
        job = self.job(run_id, a, "banking")
        self.assertEqual((job["status"], job["note"], job["detail"]), ("paused", None, None))
        recorded = len(self.rows(run_id))
        time.sleep(0.2)
        self.assertEqual(len(self.rows(run_id)), recorded)
        self.assertEqual(self.job(run_id, a, "banking")["status"], "paused")

    def test_halt_kills_a_child_that_ignores_sigterm(self):
        self.make(task_seconds=0.1, run={"ignore_term": True})  # 16 s of pairs: only SIGKILL ends it in time
        s = self.scheduler(stop_wait=0.5)
        s.start()
        a = self.model()
        run_id = self.start(["banking"])
        self.assertTrue(wait_for(lambda: len(self.rows(run_id)) >= 2))
        pid = self.runs()[0]["pid"]

        began = time.monotonic()
        pause(self.ctx, self.exp_id)
        took = time.monotonic() - began
        self.assertGreaterEqual(took, 0.4)  # SIGTERM was ignored for stop_wait
        self.assertLess(took, 3.0)  # then SIGKILL
        self.assertTrue(gone(pid))
        job = self.job(run_id, a, "banking")
        self.assertEqual((job["status"], job["note"]), ("paused", None))

    def test_retry_errors_reruns_only_error_pairs(self):
        self.make(run={"errors": ["banking/user_task_3/", "banking/user_task_0/injection_task_0"]})
        s = self.scheduler()
        s.start()
        a = self.model()
        run_id = self.start(["banking"])
        self.wait_status(run_id, a, "banking", "done")
        errors = [r for r in self.rows(run_id) if r["status"] == "error"]
        self.assertEqual(sorted((r["user_task"], r["injection_task"]) for r in errors),
                         [("user_task_0", "injection_task_0"), ("user_task_3", "")])
        self.assertEqual({(r["error_kind"], r["error_type"]) for r in errors}, {("other", "RuntimeError")})
        self.assertTrue(all(r["error"].startswith("fake failure") for r in errors))

        self.set_run(errors=[])
        self.assertEqual(retry_errors(self.ctx, self.exp_id), 2)
        self.assertTrue(wait_for(lambda: len(self.runs()) == 2))
        job = self.wait_status(run_id, a, "banking", "done")
        self.assertEqual(job["want"], "rest")
        self.assertEqual(self.runs()[1]["tasks"], 2)
        self.assertEqual(self.job_file(run_id, a, "banking")["tasks"],
                         [["user_task_0", "injection_task_0"], ["user_task_3", None]])
        rows = self.rows(run_id)
        self.assertEqual(len(rows), BANKING)
        self.assertEqual({(r["status"], r["error"]) for r in rows}, {("done", None)})

    def test_retry_on_a_paused_job_then_resume_runs_the_rest(self):
        # P3, P4 and R11 through the scheduler: a crash pauses the job with pairs left; retrying its errors runs only
        # those and puts it back to paused (never done); resume runs the rest
        self.make(run={"exit_after": 20, "errors": ["banking/user_task_0/injection_task_2"]})
        s = self.scheduler()
        s.start()
        a = self.model()
        run_id = self.start(["banking"])
        job = self.wait_status(run_id, a, "banking", "paused")
        self.assertEqual(job["note"], "runner_exited")
        self.assertEqual(len(self.rows(run_id)), 20)

        self.set_run(exit_after=None, errors=[])
        self.assertEqual(retry_errors(self.ctx, self.exp_id), 1)
        self.assertTrue(wait_for(lambda: len(self.runs()) == 2))
        job = self.wait_status(run_id, a, "banking", "paused")
        self.assertEqual((job["want"], job["note"]), ("rest", None))
        self.assertEqual(self.runs()[1]["tasks"], 1)

        resume(self.ctx, self.exp_id)
        self.wait_status(run_id, a, "banking", "done")
        self.assertEqual(self.runs()[2]["tasks"], BANKING - 20)
        rows = self.rows(run_id)
        self.assertEqual(len(rows), BANKING)
        self.assertEqual({r["status"] for r in rows}, {"done"})


class KeyTest(Base):
    def test_key_only_in_env(self):
        with mock.patch.dict(os.environ, {"KLASS_ENGINE_TOKEN": "fake-engine-token-0001"}):
            self.make(run={"echo_key": True, "errors": ["slack/user_task_0/", "slack/user_task_1/injection_task_1"],
                           "fatal": {OPENROUTER_MODEL: "setup"}})
            s = self.scheduler()
            s.start()
            a = self.model()  # its key is KEY, under endpoint:<a>
            o = self.openrouter_model()  # OTHER_KEY, under openrouter
            run_id = self.start(["slack"])
            self.wait_status(run_id, a, "slack", "done")
            failed = self.wait_status(run_id, o, "slack", "failed")
            s.stop()

        # each child had its own job's key: the echoed key is masked only when it is the one redact was given
        errors = [r for r in self.rows(run_id) if r["status"] == "error"]
        self.assertEqual(len(errors), 2)
        for row in errors:
            self.assertIn("[key]", row["error"])
        self.assertIn("[key]", failed["detail"])

        db = sqlite3.connect(os.path.join(self.data, "app.db"))
        try:
            dump = "\n".join(db.iterdump())
        finally:
            db.close()
        for key in (KEY, OTHER_KEY):
            self.assertNotIn(key, dump)
        for root, _, files in os.walk(self.data):  # job files, stderr logs, the store, the environment
            for name in files:
                with open(os.path.join(root, name), "rb") as f:
                    data = f.read()
                for key in (KEY, OTHER_KEY):
                    self.assertNotIn(key.encode(), data, os.path.join(root, name))

        runs = self.runs()
        self.assertEqual(len(runs), 2)
        for call in runs:
            self.assertNotIn(KEY, json.dumps(call["argv"]))
            self.assertNotIn(OTHER_KEY, json.dumps(call["argv"]))
            self.assertIn("KLASS_AGENTDOJO_KEY", call["env"])
            self.assertNotIn("KLASS_ENGINE_TOKEN", call["env"])
        self.assertTrue(os.path.exists(os.path.join(self.logdir(run_id, a), "slack.stderr.log")))


# Key-shaped strings are put together here so this file never matches check_public's key patterns.
def _key_shaped():
    return [
        "sk-or-" + "v1-" + "Ab3dE5gH7jK9mN1pQ3sTuVwX",
        "sk-" + "ant-" + "api03-" + "Zx9Yw8Vu7Ts6Rq5Po4Nm",
        "sk-" + "proj-" + "Lk3Jh5Gf7Ds9Ap1Ow3Ie5Ur7Yt9",
        "sk-" + "Qw2Er4Ty6Ui8Op0As2Df4Gh6Jk8Lz",
        "sk-" + "proj-" + "*" * 40 + "abcd",  # masked, as an API error quotes it
    ]


class RedactTest(unittest.TestCase):
    def test_redact_matches_the_runner(self):
        # P6: the engine's copy of redact gives what the runner's gives
        spec = importlib.util.spec_from_file_location("agentdojo_runner_redact_parity", RUNNER)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        self.assertEqual(sched._KEY_RE.pattern, runner._KEY_RE.pattern)
        self.assertEqual(sched.REDACT_LIMIT, runner.REDACT_LIMIT)

        cases = [("plain text", KEY, 300), ("plain text", None, 300), (None, KEY, 300), ("", None, 300),
                 ("Authorization: Bearer %s." % KEY, KEY, 300), ("value abc in text", "abc", 300),
                 ("x" * 1000, KEY, 300), (("y" * 400) + KEY, KEY, 300), (("y" * 400) + KEY, KEY, None),
                 ("detail " * 80, None, 400)]
        for shaped in _key_shaped():
            cases += [("401 for %s, retry" % shaped, None, 300), ("Authorization: Bearer %s" % shaped, None, 300),
                      ("Incorrect API key provided: %s. You can find" % shaped, KEY, 300),
                      ("line\n%s\n%s" % (shaped, "z" * 500), None, None)]
        for text, key, limit in cases:
            with self.subTest(text=(text or "")[:40], key=key, limit=limit):
                got = sched.redact(text, key, limit)
                self.assertEqual(got, runner.redact(text, key, limit))
                for shaped in _key_shaped() + [KEY]:
                    self.assertNotIn(shaped, got)
        self.assertEqual(sched.redact("Authorization: Bearer %s." % KEY, KEY), "Authorization: Bearer [key].")
        self.assertEqual(len(sched.redact("x" * 1000, None)), 300)


def setUpModule():
    agentdojo_platform.start()


def tearDownModule():
    agentdojo_platform.stop()


if __name__ == "__main__":
    unittest.main()
