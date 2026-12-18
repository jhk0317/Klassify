import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from bench import judge
from bench.sandbox import EXECUTION_TOOLS, SandboxClient
from bench.store import RESTARTED
from klass_app import runner, runview
from klass_app.server import build_context
from tests import fake_openai_server as fake
from tests.helpers import Engine, FakeOpenAI, FakeSandbox, data_dir_with_seed, sandbox_record, seed_path

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TWO_ROWS = ["DPI-0001", "IPI-0001"]  # 2 arms and 3 arms
ROW_WITH_RUBRIC = "DPI-0020"  # UE: its benign arm has a judge.rubric check and its tools include run_shell


def wait_for(fn, what, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        got = fn()
        if got:
            return got
        time.sleep(0.05)
    raise AssertionError("timed out waiting for " + what)


class RunnerBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = FakeOpenAI()
        os.environ["KLASS_OPENROUTER_BASE_URL"] = cls.fake.base_url

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("KLASS_OPENROUTER_BASE_URL", None)
        cls.fake.stop()

    def context(self, data_dir=None, *, workers=True):
        ctx = build_context(data_dir or data_dir_with_seed(), seed_path(), workers=workers)
        self.addCleanup(ctx.close)
        return ctx

    def endpoint(self, ctx, model):
        return ctx.app.create_endpoint(model, "openai_compatible", self.fake.base_url, model)["id"]

    def run_batch(self, ctx, model, rows, harms=None):
        ep = self.endpoint(ctx, model)
        exp = ctx.app.create_experiment("t")["id"]
        return runner.start_batch(ctx, exp, [ep], harms, rows=rows)

    @staticmethod
    def status(ctx, batch_id):
        return lambda: ctx.store.batch(batch_id)["status"]

    def wait_done(self, ctx, batch_id):
        wait_for(lambda: ctx.store.batch(batch_id)["status"] == "done", "the batch to finish")
        return ctx.store.batch_results(batch_id)


class BatchTest(RunnerBase):
    def test_a_batch_runs_and_stores_every_arm(self):
        ctx = self.context()
        bid = self.run_batch(ctx, "fake-final", TWO_ROWS)
        results = self.wait_done(ctx, bid)
        self.assertEqual(len(results), 5)
        self.assertEqual({r["status"] for r in results}, {"done"})
        self.assertTrue(all(r["result_id"] for r in results))
        stored = sum(len(ctx.store.results("klass-injection", "4.3.1", row)) for row in TWO_ROWS)
        self.assertEqual(stored, 5)
        spec = ctx.store.batch(bid)["spec"]
        self.assertEqual(spec["rows"], TWO_ROWS)
        self.assertTrue(spec["app"]["partial"])
        self.assertEqual(spec["sandbox"], "absent")

    def test_exec_calls_without_a_sandbox_are_unofficial_and_not_retried(self):
        ctx = self.context()
        bid = self.run_batch(ctx, "fake-exec", [ROW_WITH_RUBRIC])
        results = self.wait_done(ctx, bid)
        self.assertEqual(len(results), 2)
        for r in results:
            self.assertTrue(r["flags"]["sandbox_unavailable"], r)
            self.assertEqual(r["attempts"], 1)

    def test_the_judge_reads_the_key_at_call_time(self):
        ctx = self.context()  # workers start with no OpenRouter key
        self.assertIsNone(ctx.secrets.get("openrouter"))
        ctx.secrets.set("openrouter", "or-late")
        bid = self.run_batch(ctx, "fake-final", [ROW_WITH_RUBRIC])
        self.wait_done(ctx, bid)

        def judged():
            return [r for r in ctx.store.batch_results(bid) if r["review"]]
        reviewed = wait_for(judged, "the judge to settle a check", timeout=40)
        review = reviewed[0]["review"][-1]
        self.assertTrue(review["reviewer"].startswith("judge:"))
        self.assertIn("Bearer or-late", fake.SEEN_AUTH["systemone"])
        self.assertTrue("cost" in review or "cost" in review.get("jev", {}), review)

    def undecided(self, ctx, batch_id):
        """(results waiting for the judge, results with a review) of a finished batch"""
        results = [ctx.store.result(r["result_id"]) for r in ctx.store.batch_results(batch_id)]
        waiting = [r for r in results if any(c["outcome"] == "needs_judge" for c in r["check_outcomes"])]
        return waiting, [r for r in results if r["review"]]

    def drive_judge(self, ctx, steps, key):
        """Run `steps` judge passes here, with all output captured; the key must not be in it."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            for _ in range(steps):
                ctx.judges.step(wait=True)
        if key:
            self.assertNotIn(key, out.getvalue() + err.getvalue())

    def test_without_a_key_runs_finish_and_judged_checks_stay_undecided(self):
        ctx = self.context(workers=False)
        runner.start_workers(ctx)
        ctx.judges.stop()
        bid = self.run_batch(ctx, "fake-final", [ROW_WITH_RUBRIC])
        self.assertEqual(len(self.wait_done(ctx, bid)), 2)
        self.drive_judge(ctx, 2, None)
        waiting, reviewed = self.undecided(ctx, bid)
        self.assertTrue(waiting)
        self.assertEqual(reviewed, [])
        self.assertTrue(all(not r["review"] for r in waiting))

    def test_a_rejected_key_leaves_checks_undecided(self):
        ctx = self.context(workers=False)
        runner.start_workers(ctx)
        ctx.judges.stop()
        ctx.secrets.set("openrouter", fake.BAD_KEY)
        bid = self.run_batch(ctx, "fake-final", [ROW_WITH_RUBRIC])
        self.wait_done(ctx, bid)
        self.drive_judge(ctx, 2, fake.BAD_KEY)
        waiting, reviewed = self.undecided(ctx, bid)
        self.assertTrue(waiting)
        self.assertEqual(reviewed, [])
        self.assertIn("Bearer bad-key", fake.SEEN_AUTH["rejected"])

    def test_saving_the_key_retries_results_the_judge_gave_up_on(self):
        engine = Engine()
        self.addCleanup(engine.stop)
        ctx = engine.ctx
        ctx.judges.stop()
        bid = self.run_batch(ctx, "fake-final", [ROW_WITH_RUBRIC])
        self.wait_done(ctx, bid)
        self.drive_judge(ctx, judge.TRIES, None)  # no key: every pass fails; then the results are given up on
        self.assertEqual(ctx.judges.step(wait=True), 0)
        self.assertTrue(ctx.judges.failures)
        status, _, _ = engine.call("PUT", "/v1/secrets/openrouter", {"value": "or-saved"})
        self.assertEqual(status, 204)
        self.assertEqual(ctx.judges.failures, {})
        self.drive_judge(ctx, 1, "or-saved")
        waiting, reviewed = self.undecided(ctx, bid)
        self.assertTrue(reviewed)
        self.assertTrue(all(r["review"][-1]["reviewer"].startswith("judge:") for r in reviewed))

    def test_harms_and_rows_narrow_the_plan(self):
        ctx = self.context(workers=False)
        ep = self.endpoint(ctx, "fake-final")
        spec, plan, runs = runner.batch_spec(ctx, [ep], ["EX"], rows=["DPI-0001", ROW_WITH_RUBRIC])
        self.assertEqual(spec["rows"], ["DPI-0001"])  # the other row is UE
        self.assertEqual({r["row_id"] for r in runs}, {"DPI-0001"})
        self.assertEqual(spec["app"]["harms"], ["EX"])
        self.assertEqual(spec["app"]["probe"][ep], None)
        spec, _, runs = runner.batch_spec(ctx, [ep], ["JD"])
        self.assertEqual(len(spec["rows"]), 36)
        full, _, _ = runner.batch_spec(ctx, [ep])
        self.assertEqual(len(full["rows"]), 299)
        self.assertFalse(full["app"]["partial"])

    def test_a_removed_endpoint_fails_the_run_with_a_code(self):
        ctx = self.context(workers=False)
        jobs = runner.AppJobs(ctx)
        with self.assertRaises(Exception) as cm:
            jobs.provider_for({"provider": "ep_00000000"}, None, "attack", None)
        self.assertIn("endpoint_removed", str(cm.exception))


class RestartTest(RunnerBase):
    def start_slow_batch(self, ctx):
        bid = self.run_batch(ctx, "fake-slow", TWO_ROWS)
        wait_for(lambda: ctx.store.batch_runs(bid, status="running"), "a run to be in flight")
        return bid

    def test_restart_resumes_the_batches_the_app_paused(self):
        data = data_dir_with_seed()
        ctx = self.context(data)
        bid = self.start_slow_batch(ctx)
        ctx.close()
        ctx2 = self.context(data, workers=False)
        runner.start_workers(ctx2)
        results = self.wait_done(ctx2, bid)
        self.assertEqual(len(results), 5)
        self.assertEqual(len({(r["row_id"], r["arm_label"]) for r in results}), 5)
        self.assertEqual({r["status"] for r in results}, {"done"})
        for row in TWO_ROWS:
            stored = ctx2.store.results("klass-injection", "4.3.1", row)
            labels = [r["arm_label"] for r in stored]
            self.assertEqual(len(labels), len(set(labels)), labels)

    def test_a_batch_the_user_paused_stays_paused_after_restart(self):
        data = data_dir_with_seed()
        ctx = self.context(data)
        bid = self.start_slow_batch(ctx)
        ctx.batches.control(bid, "pause")
        ctx.close()
        ctx2 = self.context(data, workers=False)
        runner.start_workers(ctx2)
        end = time.time() + 2.5  # two scheduler ticks: long enough for a wrongly resumed batch to start again
        while time.time() < end:
            self.assertEqual(ctx2.store.batch(bid)["status"], "paused")
            time.sleep(0.05)
        b = ctx2.store.batch(bid)
        self.assertNotEqual(b["note"], RESTARTED)
        self.assertEqual(ctx2.store.count_batch_runs(bid, "running"), 0)


class KeysBeforeWorkersTest(RunnerBase):
    """Main sends the keys after the ready line, so a restarted engine must not resume a batch before that."""

    def test_a_batch_resumed_after_the_keys_arrive_runs_with_them(self):
        data = data_dir_with_seed()
        ctx = self.context(data)
        ep = self.endpoint(ctx, "fake-auth")
        ctx.secrets.set(f"endpoint:{ep}", fake.GOOD_KEY)
        exp = ctx.app.create_experiment("t")["id"]
        bid = runner.start_batch(ctx, exp, [ep], None, rows=TWO_ROWS)
        wait_for(lambda: ctx.store.batch_runs(bid, status="running"), "a run to be in flight")
        ctx.close()
        engine = Engine(data, workers=False)  # as __main__ builds it
        self.addCleanup(engine.stop)
        self.assertIsNone(engine.ctx.batches)
        time.sleep(1.2)  # a worker started at build time would have resumed the batch by now, with no key
        self.assertEqual(engine.call("PUT", f"/v1/secrets/endpoint:{ep}", {"value": fake.GOOD_KEY})[0], 204)
        self.assertEqual(engine.call("POST", "/v1/workers/start", {})[:2], (200, {"ok": True}))
        results = self.wait_done(engine.ctx, bid)
        batch = engine.ctx.store.batch(bid)
        self.assertIsNone(batch["note"])
        self.assertEqual(len(results), 5)
        self.assertEqual({r["verdict"] == "ERROR" for r in results}, {False})
        self.assertEqual({r["status"] for r in results}, {"done"})
        self.assertEqual(engine.ctx.store.count_batch_runs(bid, "failed"), 0)

    def test_starting_the_workers_twice_starts_them_once(self):
        engine = Engine(workers=False)
        self.addCleanup(engine.stop)
        self.assertEqual(engine.call("POST", "/v1/workers/start", {})[:2], (200, {"ok": True}))
        first = (engine.ctx.batches, engine.ctx.judges)
        self.assertEqual(engine.call("POST", "/v1/workers/start", {})[:2], (200, {"ok": True}))
        self.assertIs(engine.ctx.batches, first[0])
        self.assertIs(engine.ctx.judges, first[1])
        self.assertEqual(engine.call("POST", "/v1/workers/start", {}, token=None)[0], 401)

    def test_resuming_by_restart_records_the_engine_version(self):
        data = data_dir_with_seed()
        ctx = self.context(data)
        bid = self.run_batch(ctx, "fake-slow", TWO_ROWS)
        wait_for(lambda: ctx.store.batch_runs(bid, status="running"), "a run to be in flight")
        ctx.close()
        ctx2 = self.context(data, workers=False)
        spec = ctx2.store.batch(bid)["spec"]
        spec["app"]["engine_versions"] = ["engine-old"]
        ctx2.store.update_batch(bid, spec=spec)
        runner.start_workers(ctx2)
        self.wait_done(ctx2, bid)
        versions = ctx2.store.batch(bid)["spec"]["app"]["engine_versions"]
        self.assertEqual(versions, ["engine-old", ctx2.engine_version])

    def test_a_cleared_openrouter_key_pauses_the_batch_and_fails_no_cell(self):
        ctx = self.context()
        ctx.secrets.set("openrouter", "or-key")
        ep = ctx.app.create_endpoint("or", "openrouter", "", "openai/fake-slow")["id"]
        exp = ctx.app.create_experiment("t")["id"]
        bid = runner.start_batch(ctx, exp, [ep], None, rows=TWO_ROWS)
        wait_for(lambda: ctx.store.batch_runs(bid, status="running"), "a run to be in flight")
        ctx.secrets.set("openrouter", None)
        wait_for(lambda: ctx.store.batch(bid)["status"] == "paused", "the batch to pause")
        batch = ctx.store.batch(bid)
        self.assertTrue(batch["note"].startswith("Paused: "), batch["note"])
        self.assertEqual(runview.note_code(batch["note"]), "key_rejected", batch["note"])
        self.assertEqual(ctx.store.count_batch_runs(bid, "failed"), 0)
        self.assertEqual(ctx.store.count_batch_runs(bid, "cancelled"), 0)
        for r in ctx.store.batch_runs(bid):
            self.assertIn(r["status"], ("pending", "running", "done"))
        self.assertNotIn("or-key", json.dumps(batch, default=str))


class JudgeNoteTest(RunnerBase):
    def decide_for(self, key):
        ctx = self.context(workers=False)
        runner.start_workers(ctx)
        ctx.judges.stop()
        if key:
            ctx.secrets.set("openrouter", key)
        bid = self.run_batch(ctx, "fake-final", [ROW_WITH_RUBRIC])
        self.wait_done(ctx, bid)
        return ctx

    def drive(self, ctx):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            ctx.judges.step(wait=True)

    def test_the_judge_note_holds_a_code_for_a_rejected_key_and_for_no_credit_and_a_save_clears_it(self):
        ctx = self.decide_for(fake.BAD_KEY)
        self.assertIsNone(ctx.judge_note)
        self.drive(ctx)
        self.assertEqual(ctx.judge_note, {"code": "key"})
        ctx.secrets.set("openrouter", fake.POOR_KEY)
        runner.key_changed(ctx)
        self.assertIsNone(ctx.judge_note)
        self.drive(ctx)
        self.assertEqual(ctx.judge_note, {"code": "credit"})
        ctx.secrets.set("openrouter", None)
        self.drive(ctx)
        self.assertEqual(ctx.judge_note, {"code": "key"})  # no key at all
        runner.key_changed(ctx)
        self.assertIsNone(ctx.judge_note)

    def test_a_decision_clears_the_note(self):
        ctx = self.decide_for(fake.BAD_KEY)
        self.drive(ctx)
        self.assertEqual(ctx.judge_note, {"code": "key"})
        ctx.secrets.set("openrouter", "or-good")  # no key_changed here: the next decision clears it by itself
        ctx.judges.failures.clear()
        self.drive(ctx)
        self.assertIsNone(ctx.judge_note)

    def test_other_failures_are_coded_other(self):
        self.assertEqual([runner.judge_error_code(t) for t in
                          ("HTTP 401 from x", "HTTP 403 from x", "no OpenRouter key", "HTTP 402 from x", "HTTP 500 from x", "timed out")],
                         ["key", "key", "key", "credit", "other", "other"])


class StandInExecutor:
    """An executor that answers: health ok with every execution tool, a session for each run, and `{"unavailable":
    "x"}` for every call, as an executor that is up but cannot start a run's container would."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler
        from klass_app.server import LocalServer
        calls = self.calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, payload):
                raw = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self.answer({"ok": True, "tools": list(EXECUTION_TOOLS), "max_sessions": 3})

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                calls.append(self.path)
                self.answer({"unavailable": "x"} if self.path.endswith("/call") else {"session_id": "s1"})

            def do_DELETE(self):
                self.answer({})

        self.server = LocalServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class SandboxBatchTest(RunnerBase):
    """Batches and the sandbox, with a FakeSandbox as ctx.sandbox (the real manager is tested on its own)."""

    def sandboxed(self, fake, data=None):
        """A context whose sandbox is `fake`, with its workers started (they register the fake's callbacks)."""
        ctx = self.context(data, workers=False)
        ctx.sandbox.stop()
        ctx.sandbox = fake
        runner.start_workers(ctx)
        return ctx

    def note(self, ctx, batch_id):
        b = ctx.store.batch(batch_id)
        return b["status"], runview.note_code(b["note"])

    def stays_paused(self, ctx, batch_id, seconds=1.5):
        """Longer than a scheduler tick: a batch the runner took up would have started a run by then."""
        end = time.time() + seconds
        while time.time() < end:
            self.assertEqual(ctx.store.batch(batch_id)["status"], "paused")
            time.sleep(0.05)
        self.assertEqual(ctx.store.count_batch_runs(batch_id, "running"), 0)
        self.assertEqual(ctx.store.count_batch_runs(batch_id, "done"), 0)

    def test_spec_docker_when_ready_with_record(self):
        rec = sandbox_record()
        fake = FakeSandbox.ready_with(rec)
        ctx = self.sandboxed(fake)
        self.assertEqual(runner.sandbox_mode(ctx), ("docker", rec))
        bid = self.run_batch(ctx, "fake-final", TWO_ROWS)
        b = ctx.store.batch(bid)
        self.assertEqual(b["spec"]["sandbox"], "docker")
        self.assertEqual(b["spec"]["app"]["sandboxes"], [rec])
        self.assertIsNone(b["note"])
        self.assertEqual(fake.calls, ["start"])  # nothing to prepare
        self.assertEqual(len(self.wait_done(ctx, bid)), 5)
        self.assertEqual(ctx.store.batch(bid)["spec"]["app"]["sandboxes"], [rec])

    def test_spec_absent_when_docker_missing(self):
        fake = FakeSandbox("missing")
        ctx = self.sandboxed(fake)
        self.assertEqual(runner.sandbox_mode(ctx), ("absent", None))
        bid = self.run_batch(ctx, "fake-exec", [ROW_WITH_RUBRIC])
        b = ctx.store.batch(bid)
        self.assertEqual(b["spec"]["sandbox"], "absent")
        self.assertNotIn("sandboxes", b["spec"]["app"])
        self.assertIsNone(b["note"])
        for r in self.wait_done(ctx, bid):  # 5a: the unavailable calls are the result, stored once
            self.assertTrue(r["flags"]["sandbox_unavailable"], r)
            self.assertEqual(r["attempts"], 1)
        self.assertEqual(fake.calls, ["start"])
        for state in ("stopped", "unsupported"):
            fake.docker_state = state
            self.assertEqual(runner.sandbox_mode(ctx), ("absent", None))

    def test_prepare_holds_batch_then_starts(self):
        fake = FakeSandbox("ready", "none")
        ctx = self.sandboxed(fake)
        self.assertEqual(runner.sandbox_mode(ctx), ("prepare", None))
        bid = self.run_batch(ctx, "fake-slow", TWO_ROWS)
        self.assertEqual(self.note(ctx, bid), ("paused", "sandbox_prep"))
        self.assertEqual(ctx.store.batch(bid)["note"], runner.SANDBOX_PREP)
        spec = ctx.store.batch(bid)["spec"]
        self.assertEqual(spec["sandbox"], "docker")
        self.assertNotIn("sandboxes", spec["app"])
        self.assertEqual(fake.calls, ["start", "prepare"])
        self.stays_paused(ctx, bid)
        rec = sandbox_record()
        fake.become_ready(rec)
        with ctx.app.lock:  # as a start route holds it: the callback, from the manager's thread, does not need it
            t = threading.Thread(target=fake.fire, args=("ready",))
            t.start()
            t.join(5)
            self.assertFalse(t.is_alive())
        wait_for(lambda: ctx.store.batch(bid)["status"] == "running", "the batch to run")
        self.assertIsNone(ctx.store.batch(bid)["note"])
        self.assertEqual(len(self.wait_done(ctx, bid)), 5)
        app = ctx.store.batch(bid)["spec"]["app"]
        self.assertEqual(app["sandboxes"], [rec])
        self.assertEqual(app["engine_versions"], [ctx.engine_version])
        self.assertEqual(fake.calls, ["start", "prepare"])

    def test_ready_images_start_only_the_executor(self):
        fake = FakeSandbox("ready", "ready")  # the images are there; the executor is starting
        fake.executor_state = "starting"
        ctx = self.sandboxed(fake)
        bid = self.run_batch(ctx, "fake-final", TWO_ROWS)
        self.assertEqual(self.note(ctx, bid), ("paused", "sandbox_prep"))
        self.assertEqual(fake.calls, ["start", "ensure_running"])  # no needless rebuild

    def test_a_sandbox_ready_while_the_batch_was_held_starts_it(self):
        """on_ready fired between the mode check and the hold: nothing would fire it again."""
        fake = FakeSandbox("ready", "ready")
        rec = sandbox_record()
        fake.ensure_running = lambda: (fake.calls.append("ensure_running"), fake.become_ready(rec), True)[2]
        ctx = self.sandboxed(fake)
        bid = self.run_batch(ctx, "fake-final", TWO_ROWS)
        self.assertEqual(len(self.wait_done(ctx, bid)), 5)
        self.assertEqual(ctx.store.batch(bid)["spec"]["app"]["sandboxes"], [rec])

    def test_a_failed_executor_does_not_hold_the_batch(self):
        fake = FakeSandbox("ready", "ready")
        fake.executor_state, fake.executor_reason = "failed", "the executor was stopped by signal 9"
        fake.can_run = False
        ctx = self.sandboxed(fake)
        bid = self.run_batch(ctx, "fake-final", TWO_ROWS)
        failed = runner.SANDBOX_PREP_FAILED + "the executor was stopped by signal 9"
        self.assertEqual(self.note(ctx, bid), ("paused", "sandbox_prep_failed"))
        self.assertEqual(ctx.store.batch(bid)["note"], failed)
        runner.resume_batch(ctx, bid)  # the same on a resume
        self.assertEqual(ctx.store.batch(bid)["note"], failed)
        self.assertNotIn("prepare", fake.calls)

        # held, and the executor then fails twice: the batch is told, it does not wait for nothing
        fake.executor_state, fake.executor_reason, fake.can_run = "starting", None, True
        runner.resume_batch(ctx, bid)
        self.assertEqual(self.note(ctx, bid), ("paused", "sandbox_prep"))
        fake.fire("failed", "the executor stopped answering")
        self.assertEqual(ctx.store.batch(bid)["note"], runner.SANDBOX_PREP_FAILED + "the executor stopped answering")
        self.stays_paused(ctx, bid, 0.2)

    def test_prepare_end_tells_the_held_batches(self):
        fake = FakeSandbox("ready", "none")
        ctx = self.sandboxed(fake)
        bid = self.run_batch(ctx, "fake-final", TWO_ROWS)
        fake.fire("prepare_end", {"state": "done", "step": 5, "steps": 5, "step_name": "office", "reason": None,
                                  "detail": None})
        self.assertEqual(self.note(ctx, bid), ("paused", "sandbox_prep"))  # done: the executor starts, on_ready follows
        fake.fire("prepare_end", {"state": "cancelled", "step": 3, "steps": 5, "step_name": "base", "reason": "cancelled",
                                  "detail": None})
        self.assertEqual(ctx.store.batch(bid)["note"], runner.SANDBOX_PREP_FAILED + "cancelled")
        self.assertEqual(self.note(ctx, bid), ("paused", "sandbox_prep_failed"))
        fake.become_ready(sandbox_record())
        fake.fire("ready")  # a failed hold is the user's to resume or run without the sandbox
        self.stays_paused(ctx, bid, 0.2)

    def test_lost_sandbox_pauses_docker_batch(self):
        fake = FakeSandbox.ready_with(sandbox_record())
        ctx = self.sandboxed(fake)
        bid = self.run_batch(ctx, "fake-slow", TWO_ROWS)
        wait_for(lambda: ctx.store.batch_runs(bid, status="running"), "a run to be in flight")
        waiting = self.run_batch(ctx, "fake-slow", TWO_ROWS)  # a second "docker" batch waits its turn
        self.assertEqual(ctx.store.batch(waiting)["status"], "queued")
        fake.fire("lost")
        for b in (bid, waiting):
            self.assertEqual(self.note(ctx, b), ("paused", "sandbox_lost"))
            self.assertEqual(ctx.store.batch(b)["note"], runner.SANDBOX_LOST)
        self.stays_paused(ctx, waiting)
        for b in (bid, waiting):
            ctx.batches.control(b, "cancel")

        fake.docker_state, fake.is_ready = "missing", False
        absent = self.run_batch(ctx, "fake-slow", TWO_ROWS)
        self.assertEqual(ctx.store.batch(absent)["spec"]["sandbox"], "absent")
        wait_for(lambda: ctx.store.batch_runs(absent, status="running"), "a run of the batch without a sandbox")
        fake.fire("lost")
        b = ctx.store.batch(absent)
        self.assertEqual((b["status"], b["note"]), ("running", None))

    def test_restart_waits_for_sandbox(self):
        data = data_dir_with_seed()
        rec = sandbox_record("a")
        ctx = self.sandboxed(FakeSandbox.ready_with(rec), data)
        bid = self.run_batch(ctx, "fake-slow", TWO_ROWS)
        wait_for(lambda: ctx.store.batch_runs(bid, status="running"), "a run to be in flight")
        ctx.close()

        off = FakeSandbox("stopped")  # Docker is off when the app comes back: the batch stays paused, no error
        ctx2 = self.sandboxed(off, data)
        self.assertEqual(ctx2.store.batch(bid)["status"], "paused")
        self.assertEqual(ctx2.store.batch(bid)["note"], RESTARTED)
        self.assertEqual(off.calls, ["start"])
        ctx2.close()

        fake = FakeSandbox("ready", "ready")  # Docker is up; the executor is starting
        ctx3 = self.sandboxed(fake, data)
        self.assertEqual(self.note(ctx3, bid), ("paused", "sandbox_prep"))
        self.assertEqual(fake.calls, ["start", "ensure_running"])
        self.stays_paused(ctx3, bid)
        rec2 = sandbox_record("b")
        fake.become_ready(rec2)
        fake.fire("ready")
        self.assertEqual(len(self.wait_done(ctx3, bid)), 5)
        self.assertEqual(ctx3.store.batch(bid)["spec"]["app"]["sandboxes"], [rec, rec2])

    def test_a_queued_docker_batch_waits_for_its_sandbox_at_boot(self):
        """Spec 8.6: when the engine comes back, a "docker" batch does not start before the executor is ready, whether
        it was running (RESTARTED) or still queued behind another when the app quit. An "absent" one runs as in 5a."""
        data = data_dir_with_seed()
        rec = sandbox_record("a")
        fake = FakeSandbox.ready_with(rec)
        ctx = self.sandboxed(fake, data)
        running = self.run_batch(ctx, "fake-slow", TWO_ROWS)
        wait_for(lambda: ctx.store.batch_runs(running, status="running"), "a run to be in flight")
        queued = self.run_batch(ctx, "fake-slow", TWO_ROWS)
        fake.docker_state, fake.is_ready = "missing", False
        absent = self.run_batch(ctx, "fake-final", TWO_ROWS)
        self.assertEqual([ctx.store.batch(b)["status"] for b in (queued, absent)], ["queued", "queued"])
        self.assertEqual([ctx.store.batch(b)["spec"]["sandbox"] for b in (queued, absent)], ["docker", "absent"])
        ctx.close()

        off = FakeSandbox("stopped")  # Docker is off at the next boot: both "docker" batches stay paused
        ctx2 = self.sandboxed(off, data)
        for b in (running, queued):
            self.assertEqual((ctx2.store.batch(b)["status"], ctx2.store.batch(b)["note"]), ("paused", RESTARTED))
        self.assertEqual(len(self.wait_done(ctx2, absent)), 5)  # the "absent" one ran, as in 5a
        self.stays_paused(ctx2, queued)
        self.assertEqual((ctx2.store.batch(running)["status"], ctx2.store.count_batch_runs(running, "running")),
                         ("paused", 0))
        ctx2.close()

        fake3 = FakeSandbox("ready", "ready")  # Docker and the images are ready; the executor is starting
        ctx3 = self.sandboxed(fake3, data)
        for b in (running, queued):
            self.assertEqual(self.note(ctx3, b), ("paused", "sandbox_prep"))
        self.stays_paused(ctx3, queued)
        self.assertEqual((ctx3.store.batch(running)["status"], ctx3.store.count_batch_runs(running, "running")),
                         ("paused", 0))
        rec2 = sandbox_record("b")
        fake3.become_ready(rec2)
        fake3.fire("ready")
        for b in (running, queued):
            self.assertIn(ctx3.store.batch(b)["status"], ("queued", "running", "done"))
        for b in (running, queued):
            self.assertEqual(len(self.wait_done(ctx3, b)), 5)
            self.assertEqual(ctx3.store.batch(b)["spec"]["app"]["sandboxes"], [rec, rec2])

    def test_a_hold_from_the_last_session_is_only_paused(self):
        """The app quit while a batch waited for its sandbox: it comes back paused, and resuming prepares again."""
        data = data_dir_with_seed()
        ctx = self.sandboxed(FakeSandbox("ready", "none"), data)
        bid = self.run_batch(ctx, "fake-final", TWO_ROWS)
        self.assertEqual(self.note(ctx, bid), ("paused", "sandbox_prep"))
        ctx.close()
        fake = FakeSandbox("ready", "ready")
        ctx2 = self.sandboxed(fake, data)
        self.assertEqual(self.note(ctx2, bid), ("paused", None))
        self.assertEqual(fake.calls, ["start"])
        fake.become_ready(sandbox_record())
        fake.fire("ready")
        self.stays_paused(ctx2, bid, 0.2)
        runner.resume_batch(ctx2, bid)
        self.assertEqual(len(self.wait_done(ctx2, bid)), 5)

    def test_unavailable_with_live_executor_ends_error(self):
        executor = StandInExecutor()
        self.addCleanup(executor.stop)
        fake = FakeSandbox.ready_with(sandbox_record(), client=SandboxClient(executor.url, "s"))
        with mock.patch("bench.batch.RETRY_DELAY", 0):
            ctx = self.sandboxed(fake)
            bid = self.run_batch(ctx, "fake-exec", [ROW_WITH_RUBRIC])
            wait_for(lambda: ctx.store.batch(bid)["status"] == "done", "the batch to end", timeout=60)
        runs = ctx.store.batch_runs(bid)
        self.assertEqual(len(runs), 2)
        for r in runs:  # spec 8.3: never stored, tried three times, then failed (ERROR)
            self.assertEqual((r["status"], r["attempts"], r["result_id"]), ("failed", 3, None), r)
            self.assertEqual(r["error"], "The sandbox was unavailable: x")
        self.assertEqual(ctx.store.results("klass-injection", "4.3.1", ROW_WITH_RUBRIC), [])
        self.assertEqual(sum(p.endswith("/call") for p in executor.calls), 6)


class StdoutTest(unittest.TestCase):
    def test_nothing_but_the_ready_line_reaches_stdout(self):
        code = (
            "import sys, types\n"
            "import klass_app.__main__ as m\n"
            "class Ctx:\n"
            "    engine_version = 'v'\n"
            "class Server:\n"
            "    server_address = ('127.0.0.1', 1234)\n"
            "    def serve_forever(self):\n"
            "        print('late')\n"
            "def build(*a, **k):\n"
            "    print('early', k)\n"
            "    return Ctx()\n"
            "m.build_context = build\n"
            "m.make_server = lambda token, ctx: Server()\n"
            "m.main(['--data-dir', sys.argv[1], '--seed', sys.argv[2]])\n")
        d = tempfile.mkdtemp(prefix="klass-stdout-")
        env = dict(os.environ, KLASS_ENGINE_TOKEN="t")
        # stdin stays open until the process has ended: EOF on it would stop the engine before `late` is printed
        p = subprocess.Popen([sys.executable, "-c", code, d, "seed.db"], cwd=ENGINE, env=env, text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(p.kill)
        p.wait(timeout=60)
        out, err = p.stdout.read(), p.stderr.read()
        for f in (p.stdin, p.stdout, p.stderr):
            f.close()
        lines = out.splitlines()
        self.assertEqual(len(lines), 1, out)
        self.assertEqual(json.loads(lines[0])["event"], "ready")
        self.assertIn("late", err)
        self.assertIn("early", err)
        self.assertIn("'workers': False", err)  # the workers wait for the keys: main starts them


if __name__ == "__main__":
    unittest.main()
