"""AgentDojo jobs on a Lambda endpoint (phase 4, Task 12): a job reads its endpoint's tunnel URL at spawn, never the
stored lambda:// value; with no ready serving it is paused with note lambda and the manager is asked for one; the jobs
on an endpoint pause when its serving is lost (lambda) or gone (lambda_gone) and go on when it is ready again; a GPU
server that could not be prepared gives the jobs waiting for it lambda_failed (pre-flight F20).

A real engine context runs against tests/lambda_fakes.py (the fake Lambda API, the fake Hugging Face Hub, and the fake
ssh with the fake vLLM behind its tunnels), with its AgentDojo environment installed on phase 7's fake Python
(tests/fake_agentdojo_python.py), whose `run` command stands in for the runner. Nothing reaches a network, an instance
or a real AgentDojo. The endpoint has one ended serving from its connect launch (gpu_1x_a6000 in us-west-1), as a real
one always has (pre-flight F7). The manager's current() and demand() are watched: neither may be called while the
calling thread holds the app store's lock or the batch runner's (pre-flight F5).
"""
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request

from klass_app import agentdojo_env as ae
from klass_app import lambda_manager, runner
from klass_app.agentdojo_runs import pause, resume, start
from klass_app.agentdojo_sched import AgentDojoScheduler
from tests import agentdojo_platform
from tests import fake_agentdojo_python as fake
from tests.lambda_fakes import HF_TOKEN, LAMBDA_KEY, VLLM_KEY, LambdaFakes

TICK = 0.05
SLACK = ae.planned("slack")  # 126 pairs
FORBIDDEN = (LAMBDA_KEY, HF_TOKEN, VLLM_KEY, "203.0.113.", "jupyter", "ssh-ed25519")


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


class Base(unittest.TestCase):
    boot_seconds = 0.2
    task_seconds = 0.05  # a slack job runs about 6 s on the fake Python

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="klass-agentdojo-lambda-")
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.patch(lambda_manager, "STATUS_EVERY", 0.2)
        self.fakes = LambdaFakes(self.tmp, boot_seconds=self.boot_seconds)
        self.addCleanup(self.fakes.close)
        self.ctx = self.fakes.ctx()
        self.mgr = self.ctx.lambda_mgr
        self.ep = self.fakes.endpoint()["id"]
        self.ctx.app.add_serving(self.ep, purpose="connect", instance_type="gpu_1x_a6000",
                                 description="RTX A6000 (48 GB)", gpu="A6000", gpus=1, region="us-west-1",
                                 price_cents_per_hour=109, status="ended", step=7, end_reason="idle",
                                 ended_at="2026-12-17T09:00:00.000000Z")
        self.agentdojo_on_the_fake_python()
        self.watch_the_manager()

    def patch(self, obj, name, value):
        old = getattr(obj, name)
        setattr(obj, name, value)
        self.addCleanup(setattr, obj, name, old)

    def agentdojo_on_the_fake_python(self):
        """The context's AgentDojo environment on the fake Python, installed, and a scheduler on it (started with the
        workers, as the engine starts it). ctx.close() stops both."""
        fake_dir = os.path.join(self.tmp, "fake-python")
        os.makedirs(fake_dir)
        self.state_path = os.path.join(fake_dir, "state.json")
        self.calls_file = os.path.join(self.tmp, "agentdojo_calls.jsonl")
        env = ae.AgentDojoEnv(self.ctx.data_dir, base=fake.install(fake_dir, {"calls_file": self.calls_file,
                                                                              "task_seconds": self.task_seconds}))
        self.ctx.agentdojo_env = env
        self.ctx.agentdojo = AgentDojoScheduler(self.ctx, tick=TICK, stop_wait=5.0)
        ended = threading.Event()
        env.on_done(lambda state: ended.set())
        env.install()
        self.assertTrue(ended.wait(30), "the install did not end")
        self.assertEqual(env.status()["state"], "ready")

    def watch_the_manager(self):
        """Record every demand() and every current() or demand() made while the caller holds the app store's lock or
        the batch runner's; the test fails at its end if there was one."""
        self.demands, self.under_lock = [], []
        for name in ("current", "demand"):
            real = getattr(self.mgr, name)

            def watched(endpoint_id, _real=real, _name=name):
                batches = self.ctx.batches
                if self.ctx.app.lock._is_owned() or (batches is not None and batches.cv._is_owned()):
                    self.under_lock.append((_name, threading.current_thread().name))
                if _name == "demand":
                    self.demands.append((endpoint_id, threading.current_thread().name))
                return _real(endpoint_id)

            setattr(self.mgr, name, watched)
        self.addCleanup(lambda: self.assertEqual(self.under_lock, [], "a manager call under a store or runner lock"))

    # --- setting up --------------------------------------------------------------------------------------------
    def workers(self):
        runner.start_workers(self.ctx)

    def api_endpoint(self, model):
        """An API model: the fake Python's runner never connects to it."""
        return self.ctx.app.create_endpoint(model, "openai_compatible", "http://127.0.0.1:9/v1", model)["id"]

    def experiment(self, *endpoint_ids):
        exp = self.ctx.app.create_experiment("e")["id"]
        for eid in endpoint_ids:
            self.ctx.app.add_model(exp, eid)
        return exp

    def start(self, exp, suites=("slack",)):
        return start(self.ctx, self.ctx.app.experiment(exp), list(suites))["run_id"]

    def ready_serving(self):
        """A serving of the endpoint launched and ready (as a batch's GPU table launches one); its row."""
        self.mgr.launch(self.ep, instance_type="gpu_1x_a6000", region="us-west-1", purpose="batch")
        self.fakes.wait(lambda: self.mgr.current(self.ep) is not None, 30)
        return self.live()[-1]

    def set_run(self, **cfg):
        fake.edit(self.state_path, lambda st: st.__setitem__("run", dict(st.get("run") or {}, **cfg)))

    def environ(self, **values):
        """Set (a text) or remove (None) these variables of the engine's environment until the test ends."""
        for name, value in values.items():
            old = os.environ.get(name)
            self.addCleanup(lambda n=name, v=old: os.environ.__setitem__(n, v) if v is not None
                            else os.environ.pop(n, None))
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def hold_the_batch_part(self):
        """The batch part of an on_lost fired in a thread named test-ender waits until the returned release is set:
        the serving's row already says ended and the manager has forgotten it, while its AgentDojo jobs have not heard
        (they hear after the batch part). Returns (entered, release)."""
        entered, release = threading.Event(), threading.Event()
        real = runner._using

        def using(ctx, endpoint_id, where):
            if threading.current_thread().name == "test-ender":
                entered.set()
                release.wait(30)
            return real(ctx, endpoint_id, where)

        self.patch(runner, "_using", using)
        self.addCleanup(release.set)
        return entered, release

    # --- reading -----------------------------------------------------------------------------------------------
    def job(self, run_id, endpoint_id, suite="slack"):
        return next(j for j in self.ctx.app.agentdojo_jobs(run_id)
                    if (j["endpoint_id"], j["suite"]) == (endpoint_id, suite))

    def state(self, run_id, endpoint_id, suite="slack"):
        job = self.job(run_id, endpoint_id, suite)
        return job["status"], job["note"]

    def until(self, run_id, endpoint_id, status, note=None, suite="slack", timeout=20):
        self.fakes.wait(lambda: self.state(run_id, endpoint_id, suite) == (status, note), timeout)
        return self.job(run_id, endpoint_id, suite)

    def logdir(self, run_id, endpoint_id):
        return os.path.join(self.ctx.data_dir, "agentdojo", "runs", run_id, endpoint_id)

    def job_path(self, run_id, endpoint_id, suite="slack"):
        return os.path.join(self.logdir(run_id, endpoint_id), suite + ".job.json")

    def job_file(self, run_id, endpoint_id, suite="slack"):
        with open(self.job_path(run_id, endpoint_id, suite), encoding="utf-8") as f:
            return json.load(f)

    def runs(self, run_id=None, endpoint_id=None, suite="slack"):
        """The fake's `run` calls (a runner child each), in the order they started; with run_id, that job's only."""
        if not os.path.exists(self.calls_file):
            return []
        with open(self.calls_file, encoding="utf-8") as f:
            calls = [json.loads(line) for line in f if line.strip()]
        calls = [c for c in calls if c["argv"][2:3] == ["run"]]
        if run_id is not None:
            calls = [c for c in calls if c["argv"][3] == self.job_path(run_id, endpoint_id, suite)]
        return calls

    def rows(self, run_id, endpoint_id=None):
        return self.ctx.app.agentdojo_tasks(run_id, endpoint_id)

    def running(self, run_id, endpoint_id, suite="slack"):
        """The job runs: its status says so and its child has stored a pair; returns the child's pid."""
        self.fakes.wait(lambda: self.state(run_id, endpoint_id, suite) == ("running", None)
                        and self.runs(run_id, endpoint_id, suite) and self.rows(run_id, endpoint_id), 30)
        return self.runs(run_id, endpoint_id, suite)[-1]["pid"]

    def launches(self):
        return [c for c in self.fakes.lambda_calls()
                if c["method"] == "POST" and c["path"] == "/instance-operations/launch"]

    def live(self):
        return self.ctx.app.servings(self.ep, live=True)

    def assert_no_secrets(self, text):
        for bad in FORBIDDEN:
            self.assertNotIn(bad, text)


class SpawnTest(Base):
    boot_seconds = 2.0  # the wait for the GPU server lasts long enough to be seen

    def test_spawn_uses_the_tunnel_url(self):
        self.workers()
        self.ready_serving()
        url = self.mgr.current(self.ep)[1]
        exp = self.experiment(self.ep)
        run_id = self.start(exp)
        self.until(run_id, self.ep, "done", timeout=60)

        job = self.job(run_id, self.ep)
        self.assertTrue(job["base_url"].startswith("lambda://"), job["base_url"])  # the row keeps the stored value
        llm = self.job_file(run_id, self.ep)["llm"]
        self.assertEqual(llm, {"class": "openai", "model": self.ctx.app.endpoint(self.ep)["model"], "base_url": url,
                               "extra_body": None})
        self.assertRegex(url, r"^http://127\.0\.0\.1:\d+/v1$")
        with open(self.job_path(run_id, self.ep), encoding="utf-8") as f:
            text = f.read()
        self.assertNotIn("lambda://", text)
        self.assert_no_secrets(text)
        self.assertEqual(len(self.runs(run_id, self.ep)), 1)
        self.assertEqual(len(self.rows(run_id)), SLACK)
        self.assertEqual(self.demands, [])  # it was ready: nothing to ask for
        self.assertEqual(len(self.launches()), 1)

    def test_spawn_without_a_ready_serving_pauses_and_demands(self):
        self.workers()
        exp = self.experiment(self.ep)
        run_id = self.start(exp)
        job = self.until(run_id, self.ep, "paused", "lambda")
        self.assertIsNone(job["detail"])
        self.assertEqual(self.runs(), [])  # no child
        self.assertIn((self.ep, "agentdojo-scheduler"), self.demands)
        self.fakes.wait(self.launches)
        live = self.fakes.wait(self.live)
        self.assertEqual([(s["purpose"], s["instance_type"], s["region"]) for s in live],
                         [("batch", "gpu_1x_a6000", "us-west-1")])  # demand() launched the last serving's GPU type
        self.assertEqual(runner.lambda_uses(self.ctx, self.ep)["agentdojo"], 1)
        self.assertTrue(self.mgr.in_use(self.ep))

        self.until(run_id, self.ep, "done", timeout=60)  # its on_ready queued it again
        self.assertEqual(len(self.runs(run_id, self.ep)), 1)
        self.assertEqual(self.job_file(run_id, self.ep)["llm"]["base_url"], self.mgr.current(self.ep)[1])
        self.assertEqual(len(self.rows(run_id)), SLACK)
        self.assertEqual(len(self.launches()), 1)


class LossTest(Base):
    def test_lost_pauses_only_that_endpoints_jobs(self):
        self.workers()
        self.ready_serving()
        api = self.api_endpoint("api-model")
        exp1, exp2 = self.experiment(self.ep, api), self.experiment(self.ep)
        run1, run2 = self.start(exp1), self.start(exp2)
        lambda_pid, api_pid = self.running(run1, self.ep), self.running(run1, api)
        self.running(run2, self.ep)
        pause(self.ctx, exp2)  # the user pauses the other experiment's job on the same endpoint
        self.assertEqual(self.state(run2, self.ep), ("paused", None))
        first_url = self.job_file(run1, self.ep)["llm"]["base_url"]

        self.fakes.edit_ssh(lambda st: st.update(drop_tunnels=True))
        self.until(run1, self.ep, "paused", "lambda")
        self.fakes.wait(lambda: gone(lambda_pid))
        self.assertEqual(self.state(run1, api), ("running", None))  # the API model's job goes on
        self.assertFalse(gone(api_pid))
        self.assertIn((run1, api, "slack"), self.ctx.agentdojo.running())
        self.assertNotIn((run1, self.ep, "slack"), self.ctx.agentdojo.running())
        self.assertEqual(self.state(run2, self.ep), ("paused", None))
        self.assertEqual(runner.lambda_uses(self.ctx, self.ep)["agentdojo"], 2)

        self.fakes.edit_ssh(lambda st: st.update(drop_tunnels=False))
        self.until(run1, self.ep, "done", timeout=60)  # on_ready queued it again, on the serving's tunnel
        self.assertEqual(len(self.runs(run1, self.ep)), 2)
        self.assertEqual(self.job_file(run1, self.ep)["llm"]["base_url"], self.mgr.current(self.ep)[1])
        self.assertTrue(first_url.startswith("http://127.0.0.1:"))
        rows = self.rows(run1, self.ep)
        self.assertEqual(len(rows), SLACK)  # the pairs the halt cut off ran again
        self.assertEqual({r["status"] for r in rows}, {"done"})
        self.until(run1, api, "done", timeout=30)
        self.assertEqual(len(self.runs(run1, api)), 1)
        self.assertEqual(self.state(run2, self.ep), ("paused", None))  # the user's pause holds
        self.assertEqual(len(self.runs(run2, self.ep)), 1)
        self.assertEqual(len(self.launches()), 1)

    def test_a_running_job_is_paused_gone_when_its_serving_ends(self):
        self.workers()
        serving = self.ready_serving()
        exp = self.experiment(self.ep)
        run_id = self.start(exp)
        pid = self.running(run_id, self.ep)
        self.assertTrue(self.mgr.terminate(serving["id"], reason="user"))  # the user's 종료
        self.until(run_id, self.ep, "paused", "lambda_gone")
        self.fakes.wait(lambda: gone(pid))
        time.sleep(1.0)  # several scheduler ticks and monitor passes: nothing launches it again (F6)
        self.assertEqual(self.state(run_id, self.ep), ("paused", "lambda_gone"))
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(self.live(), [])
        self.assertEqual(self.demands, [])


class GoneWindowTest(Base):
    def test_a_job_queued_before_the_end_never_launches_a_gpu(self):
        """F6 in session: the serving ends (the user's 종료) while a job on it is queued and a slot frees up before the
        job hears. It must not ask for a new GPU: it gets lambda_gone at its turn. A job made or resumed after the end
        is the user's new consent and launches one at its turn."""
        self.workers()
        serving = self.ready_serving()
        sched = self.ctx.agentdojo
        sched.max_procs = 0  # no free slot: the job stays queued
        exp = self.experiment(self.ep)
        run_id = self.start(exp)
        time.sleep(0.3)
        self.assertEqual(self.state(run_id, self.ep), ("queued", None))
        entered, release = self.hold_the_batch_part()
        ender = threading.Thread(target=self.mgr.terminate, args=(serving["id"],), kwargs={"reason": "user"},
                                 name="test-ender", daemon=True)
        ender.start()
        self.assertTrue(entered.wait(30), "on_lost did not come")
        self.assertEqual(self.live(), [])  # the row says ended; the job has not heard
        self.assertEqual(self.state(run_id, self.ep), ("queued", None))
        sched.max_procs = 4  # a slot frees up in that window
        sched.wake()
        self.fakes.wait(lambda: self.state(run_id, self.ep) != ("queued", None))
        self.assertEqual(self.state(run_id, self.ep), ("paused", "lambda_gone"))
        time.sleep(0.5)
        release.set()
        ender.join(30)
        time.sleep(1.0)  # several scheduler ticks and monitor passes: nothing launches a GPU
        self.assertEqual(self.state(run_id, self.ep), ("paused", "lambda_gone"))
        self.assertIsNone(self.job(run_id, self.ep)["detail"])
        self.assertEqual(self.demands, [])
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(self.live(), [])
        self.assertEqual(self.runs(), [])

        later = self.start(self.experiment(self.ep))  # made after the end: it asks for a GPU at its turn
        self.until(later, self.ep, "paused", "lambda")
        resume(self.ctx, exp)  # resumed after the end: it waits for that GPU too
        self.until(later, self.ep, "done", timeout=60)
        self.until(run_id, self.ep, "done", timeout=60)
        self.assertEqual(len(self.launches()), 2)
        url = self.mgr.current(self.ep)[1]
        self.assertEqual([self.job_file(r, self.ep)["llm"]["base_url"] for r in (run_id, later)], [url, url])


class RestartTest(Base):
    def test_a_job_left_running_on_an_ended_serving_is_gone_at_start(self):
        """F6 across quit: the engine stopped while the job ran, and its serving ended while the app was closed (종료하고
        닫기: a terminate Lambda confirmed during close(), when on_lost is silent). At the next start the job gets
        lambda_gone; it never launches a GPU. The API model's job left running is queued again, as before."""
        only = self.ctx.app.servings(self.ep)
        self.assertEqual(len(only), 1)
        self.ctx.app.update_serving(only[0]["id"], end_reason="quit")  # ended before the job's last write
        api = self.api_endpoint("api-model")
        exp = self.experiment(self.ep, api)
        run_id = self.start(exp)
        for eid in (self.ep, api):
            self.ctx.app.update_agentdojo_job(run_id, eid, "slack", status="running")
        self.workers()
        self.assertEqual(self.state(run_id, self.ep), ("paused", "lambda_gone"))
        self.assertIsNone(self.job(run_id, self.ep)["detail"])
        self.until(run_id, api, "done", timeout=60)
        time.sleep(0.5)
        self.assertEqual(self.state(run_id, self.ep), ("paused", "lambda_gone"))
        self.assertEqual(self.launches(), [])
        self.assertEqual(self.demands, [])
        self.assertEqual(self.runs(run_id, self.ep), [])
        self.assertEqual(len(self.runs(run_id, api)), 1)

    def test_a_job_left_running_on_a_live_serving_waits_for_the_reattach(self):
        """A serving still live in the rows is carried (the manager reattaches it): the job waits for it (paused, lambda)
        and asks for nothing itself (I4); the reattach's on_ready queues it."""
        row = self.ctx.app.add_serving(self.ep, purpose="batch", instance_type="gpu_1x_a6000",
                                       description="RTX A6000 (48 GB)", gpu="A6000", gpus=1, region="us-west-1",
                                       price_cents_per_hour=109, status="ready", step=7)
        self.addCleanup(self.ctx.app.update_serving, row["id"], status="ended", end_reason="idle",
                        ended_at="2026-12-17T10:00:00.000000Z")
        exp = self.experiment(self.ep)
        run_id = self.start(exp)
        self.ctx.app.update_agentdojo_job(run_id, self.ep, "slack", status="running")
        self.ctx.agentdojo.max_procs = 0  # nothing starts: what start() left is seen
        self.ctx.agentdojo.start()
        self.assertEqual(self.state(run_id, self.ep), ("paused", "lambda"))
        time.sleep(0.3)
        self.assertEqual(self.demands, [])


class CarriedStartTest(Base):
    """I4: at start, a Lambda job left running, or waiting with note lambda, never asks for a GPU itself. With a live
    serving it waits (paused, lambda) for the reattach, whose on_ready queues it, whose on_lost "gone" gives it
    lambda_gone and whose on_failed gives it lambda_failed; a serving that is failed already gives lambda_failed, and
    with none live (or one being ended) it is lambda_gone."""

    def reopen(self, meanwhile=None):
        """The app quits with the serving on and opens again: the manager stops (nothing is terminated), meanwhile()
        changes what the rows and Lambda say, and a new manager on the same rows carries the serving. Neither it nor the
        AgentDojo scheduler is started."""
        self.mgr.stop()
        if meanwhile is not None:
            meanwhile()
        self.ctx.lambda_mgr = lambda_manager.LambdaManager(self.ctx, interval=0.05, boot_poll=0.05)
        self.mgr = self.ctx.lambda_mgr
        self.watch_the_manager()

    def left(self, status="running", note=None):
        """A job of a new experiment on the endpoint, as the last engine left it."""
        run_id = self.start(self.experiment(self.ep))
        self.ctx.app.update_agentdojo_job(run_id, self.ep, "slack", status=status, note=note)
        return run_id

    def hold_the_gone_part(self):
        """The batch part of an on_lost "gone" the monitor fires waits until the returned release is set: the row says
        ended and the manager has forgotten the serving, while the AgentDojo jobs have not heard."""
        entered, release = threading.Event(), threading.Event()
        real = runner._using

        def using(ctx, endpoint_id, where):
            if threading.current_thread().name == "lambda-monitor" and "queued" in where:
                entered.set()
                release.wait(30)
            return real(ctx, endpoint_id, where)

        self.patch(runner, "_using", using)
        self.addCleanup(release.set)
        return entered, release

    def test_jobs_on_a_carried_serving_wait_for_the_reattach_and_go_on(self):
        serving = self.ready_serving()
        self.reopen()
        running, waiting = self.left("running"), self.left("paused", "lambda")
        self.workers()
        self.until(running, self.ep, "done", timeout=60)
        self.until(waiting, self.ep, "done", timeout=60)
        self.assertEqual(self.demands, [])  # the reattach carried them on; nothing asked for a GPU
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual([r["id"] for r in self.live()], [serving["id"]])
        url = self.mgr.current(self.ep)[1]
        self.assertEqual([self.job_file(r, self.ep)["llm"]["base_url"] for r in (running, waiting)], [url, url])

    def test_a_carried_serving_found_gone_never_launches_a_gpu(self):
        """The first pass finds the instance gone and dates its end back to the watchdog's limit, before start() touched
        the job: a job queued by start() would pass _ended_under in the window before it hears, and launch a GPU."""
        serving = self.ready_serving()
        long_ago = lambda_manager._iso(time.time() - 13 * 3600)

        def watchdog_ended_it():
            self.ctx.app.update_serving(serving["id"], last_heartbeat_at=long_ago, heartbeat_running=True,
                                        last_seen_at=long_ago)
            self.fakes.edit_lambda(lambda s: s["instances"].pop(serving["instance_id"]))
        self.reopen(watchdog_ended_it)
        run_id = self.left("running")
        sched = self.ctx.agentdojo
        sched.max_procs = 0  # no free slot until the window below
        entered, release = self.hold_the_gone_part()
        self.workers()
        self.assertTrue(entered.wait(30), "on_lost did not come")
        row = self.ctx.app.serving(serving["id"])
        self.assertEqual((row["status"], row["end_reason"]), ("ended", "gone"))
        self.assertLess(lambda_manager._epoch(row["ended_at"]),
                        lambda_manager._epoch(self.job(run_id, self.ep)["updated_at"]))  # dated back
        sched.max_procs = 4  # a slot frees up in the window
        sched.wake()
        time.sleep(0.5)
        release.set()
        self.until(run_id, self.ep, "paused", "lambda_gone")
        time.sleep(0.5)  # several scheduler ticks and monitor passes
        self.assertEqual(self.state(run_id, self.ep), ("paused", "lambda_gone"))
        self.assertEqual(self.demands, [])
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(self.live(), [])
        self.assertEqual(self.runs(), [])

    def test_a_job_waiting_for_a_serving_that_ended_while_closed_is_gone(self):
        run_id = self.left("paused", "lambda")
        self.ctx.agentdojo.max_procs = 0
        self.ctx.agentdojo.start()
        self.assertEqual(self.state(run_id, self.ep), ("paused", "lambda_gone"))
        self.assertIsNone(self.job(run_id, self.ep)["detail"])

    def carried_row(self, **fields):
        row = dict(purpose="batch", instance_type="gpu_1x_a6000", description="RTX A6000 (48 GB)", gpu="A6000", gpus=1,
                   region="us-west-1", price_cents_per_hour=109, step=6, instance_id="fake-instance-9999")
        row.update(fields)
        row = self.ctx.app.add_serving(self.ep, **row)
        self.addCleanup(self.ctx.app.update_serving, row["id"], status="ended", end_reason="idle",
                        ended_at="2026-12-17T10:00:00.000000Z", terminate_pending=False)
        return row

    def test_a_job_on_a_serving_that_failed_is_told_so_at_start(self):  # nothing fires on_failed for it again
        self.carried_row(status="failed", reason="vllm_failed")
        run_id = self.left("running")
        self.ctx.agentdojo.max_procs = 0
        self.ctx.agentdojo.start()
        job = self.job(run_id, self.ep)
        self.assertEqual((job["status"], job["note"], job["detail"]), ("paused", "lambda_failed", "vllm_failed"))

    def test_a_job_on_a_serving_being_ended_is_gone_at_start(self):
        self.carried_row(status="terminating", terminate_pending=True, end_reason="quit", step=7)
        run_id = self.left("running")
        self.ctx.agentdojo.max_procs = 0
        self.ctx.agentdojo.start()
        self.assertEqual(self.state(run_id, self.ep), ("paused", "lambda_gone"))

    def test_an_api_models_job_left_running_is_queued_again(self):
        api = self.api_endpoint("api-model")
        run_id = self.start(self.experiment(api))
        self.ctx.app.update_agentdojo_job(run_id, api, "slack", status="running")
        self.ctx.agentdojo.max_procs = 0
        self.ctx.agentdojo.start()
        self.assertEqual(self.state(run_id, api), ("queued", None))


class ShutdownTest(Base):
    def test_a_spawn_during_shutdown_waits_for_the_next_start(self):  # I5
        """Context.close() stops the manager first: a job the scheduler takes up meanwhile is refused with stopping,
        which is no failure of its GPU server. It stays paused with note lambda, which the next start() carries."""
        self.workers()
        self.ready_serving()
        sched = self.ctx.agentdojo
        sched.max_procs = 0
        run_id = self.start(self.experiment(self.ep))
        time.sleep(0.3)
        self.assertEqual(self.state(run_id, self.ep), ("queued", None))
        self.mgr.stop()
        sched.max_procs = 4
        sched.wake()
        self.until(run_id, self.ep, "paused", "lambda")
        self.assertEqual([d[0] for d in self.demands], [self.ep])
        time.sleep(0.5)
        job = self.job(run_id, self.ep)
        self.assertEqual((job["status"], job["note"], job["detail"]), ("paused", "lambda", None))
        self.assertEqual(self.runs(), [])

class ProxyTest(Base):
    def test_a_lambda_jobs_child_reaches_the_tunnel_directly(self):
        """The tunnel is local (R-P4-14): with HTTP_PROXY in the engine's environment, a Lambda job's runner gets
        NO_PROXY and no_proxy naming 127.0.0.1 and localhost after what the engine had, so no proxy sees the vLLM key.
        An API model's runner gets the engine's own values, as before. The engine is closed before the variables come
        back, and urlopen's opener (kept as it was) after them, so none built from the proxy outlives the test."""
        self.workers()
        self.ready_serving()
        api = self.api_endpoint("api-model")
        self.patch(urllib.request, "_opener", urllib.request._opener)  # runs last
        proxies = dict.fromkeys(("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"))
        self.environ(HTTP_PROXY="http://127.0.0.1:9", http_proxy="http://127.0.0.1:9", **proxies)
        self.addCleanup(self.fakes.close)  # runs first
        first = self.start(self.experiment(self.ep, api))
        self.running(first, self.ep)
        self.running(first, api)
        self.assertEqual(self.runs(first, self.ep)[-1]["no_proxy"],
                         {"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"})
        self.assertEqual(self.runs(first, api)[-1]["no_proxy"], {})

        self.environ(NO_PROXY="corp.example")  # the engine's own NO_PROXY is kept
        second = self.start(self.experiment(self.ep, api))
        self.running(second, self.ep)
        self.running(second, api)
        merged = "corp.example,127.0.0.1,localhost"
        self.assertEqual(self.runs(second, self.ep)[-1]["no_proxy"], {"NO_PROXY": merged, "no_proxy": merged})
        self.assertEqual(self.runs(second, api)[-1]["no_proxy"], {"NO_PROXY": "corp.example"})
        host = self.job_file(second, self.ep)["llm"]["base_url"].split("/")[2]  # 127.0.0.1:<port>
        self.assertTrue(urllib.request.proxy_bypass_environment(host, {"http": "http://127.0.0.1:9", "no": merged}))


class WaitingTest(Base):
    boot_seconds = 2.0  # the wait for the GPU server lasts long enough to act on

    def test_a_job_waiting_for_its_gpu_hears_that_it_is_gone(self):
        self.workers()
        exp = self.experiment(self.ep)
        run_id = self.start(exp)
        self.until(run_id, self.ep, "paused", "lambda")
        self.fakes.wait(self.launches)  # the instance is launched and boots
        serving = self.live()[-1]
        self.assertTrue(self.mgr.abort(serving["id"]))  # the user's 중단 while it boots
        self.until(run_id, self.ep, "paused", "lambda_gone")
        time.sleep(1.0)
        self.assertEqual(self.state(run_id, self.ep), ("paused", "lambda_gone"))  # never waits for nothing
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(self.runs(), [])

        resume(self.ctx, exp)  # 이어서 돌리기 launches it again
        self.until(run_id, self.ep, "done", timeout=60)
        self.assertEqual(len(self.launches()), 2)
        self.assertEqual(self.job_file(run_id, self.ep)["llm"]["base_url"], self.mgr.current(self.ep)[1])

    def test_the_users_pause_holds_a_job_waiting_for_its_gpu(self):
        self.workers()
        api = self.api_endpoint("api-model")
        exp = self.experiment(self.ep, api)
        run_id = self.start(exp)
        self.until(run_id, self.ep, "paused", "lambda")
        self.running(run_id, api)
        pause(self.ctx, exp)
        self.assertEqual(self.state(run_id, self.ep), ("paused", None))
        self.assertEqual(self.state(run_id, api), ("paused", None))
        self.fakes.wait(lambda: self.mgr.current(self.ep) is not None, 30)
        time.sleep(0.5)  # its on_ready has come and gone
        self.assertEqual(self.state(run_id, self.ep), ("paused", None))
        self.assertEqual(self.runs(run_id, self.ep), [])

        resume(self.ctx, exp)
        self.until(run_id, self.ep, "done", timeout=60)
        self.until(run_id, api, "done", timeout=30)
        self.assertEqual(self.job_file(run_id, self.ep)["llm"]["base_url"], self.mgr.current(self.ep)[1])


class FailedTest(Base):
    def test_a_failed_prep_gives_lambda_failed_and_resume_retries_it(self):
        self.fakes.set_step("vllm_start", code=1, err="docker: boom\n")
        self.workers()
        exp = self.experiment(self.ep)
        run_id = self.start(exp)
        job = self.until(run_id, self.ep, "paused", "lambda_failed", timeout=30)
        failed = self.live()[-1]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(job["detail"], failed["reason"])
        self.assertEqual(self.runs(), [])
        self.assertEqual(runner.lambda_uses(self.ctx, self.ep)["agentdojo"], 1)

        self.fakes.clear_step("vllm_start")
        resume(self.ctx, exp)  # 이어서 돌리기: the failed server is retried from its failed step
        self.until(run_id, self.ep, "done", timeout=60)
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(self.live()[-1]["id"], failed["id"])
        self.assertEqual(self.job_file(run_id, self.ep)["llm"]["base_url"], self.mgr.current(self.ep)[1])

    def test_needs_gpu_at_spawn_gives_lambda_failed(self):
        self.fakes.edit_lambda(lambda s: s["types"]["gpu_1x_a6000"].update(regions_with_capacity_available=[]))
        self.workers()
        exp = self.experiment(self.ep)
        run_id = self.start(exp)
        job = self.until(run_id, self.ep, "paused", "lambda_failed")
        self.assertEqual(job["detail"], "no_capacity")
        self.assertIn((self.ep, "agentdojo-scheduler"), self.demands)
        time.sleep(0.5)
        self.assertEqual(self.state(run_id, self.ep), ("paused", "lambda_failed"))
        self.assertEqual(self.launches(), [])
        self.assertEqual(self.runs(), [])


class UseTest(Base):
    def test_agentdojo_jobs_count_as_in_use(self):
        self.workers()
        serving = self.ready_serving()
        self.fakes.wait(lambda: self.ctx.app.serving(serving["id"])["idle_since"] is not None)  # nothing uses it yet
        self.assertEqual(runner.lambda_uses(self.ctx, self.ep), {"batches": 0, "paused_only": False, "agentdojo": 0})
        exp = self.experiment(self.ep)
        run_id = self.start(exp, ("slack", "banking"))
        self.running(run_id, self.ep)
        self.running(run_id, self.ep, "banking")
        self.assertEqual(runner.lambda_uses(self.ctx, self.ep)["agentdojo"], 2)
        pause(self.ctx, exp)  # the user's pause: paused jobs still use it
        self.assertEqual(runner.lambda_uses(self.ctx, self.ep), {"batches": 0, "paused_only": False, "agentdojo": 2})
        self.assertTrue(self.mgr.in_use(self.ep))
        self.fakes.wait(lambda: self.ctx.app.serving(serving["id"])["idle_since"] is None)
        time.sleep(0.6)  # many monitor passes: the idle wait never starts
        self.assertIsNone(self.ctx.app.serving(serving["id"])["idle_since"])

        resume(self.ctx, exp)
        self.until(run_id, self.ep, "done", timeout=60)
        self.until(run_id, self.ep, "done", suite="banking", timeout=60)
        self.assertEqual(runner.lambda_uses(self.ctx, self.ep)["agentdojo"], 0)
        self.assertFalse(self.mgr.in_use(self.ep))
        self.fakes.wait(lambda: self.ctx.app.serving(serving["id"])["idle_since"] is not None)  # done jobs do not count


class HaltTest(Base):
    def test_halt_by_endpoint(self):
        s = self.ctx.agentdojo
        s.start()
        a, b = self.api_endpoint("model-a"), self.api_endpoint("model-b")
        run_id = self.start(self.experiment(a, b))
        pid_a, pid_b = self.running(run_id, a), self.running(run_id, b)
        self.ctx.app.update_agentdojo_job(run_id, a, "slack", status="paused")  # as pause_endpoint sets it first
        s.halt(run_id, a)
        self.assertTrue(gone(pid_a))
        self.assertFalse(gone(pid_b))
        self.assertEqual(s.running(), [(run_id, b, "slack")])
        self.assertEqual(self.state(run_id, a), ("paused", None))
        self.assertEqual(self.state(run_id, b), ("running", None))


def setUpModule():
    agentdojo_platform.start()


def tearDownModule():
    agentdojo_platform.stop()


if __name__ == "__main__":
    unittest.main()
