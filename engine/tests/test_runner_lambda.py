"""Batches with a Lambda endpoint (phase 4, Task 11): the GPU server is launched when the batch's turn comes and the batch
is held while it is prepared; a lost tunnel or a gone instance pauses it without storing the runs it cut off; after a
restart it goes on on the same server; and each serving it ran on is recorded in its spec.

A real engine with its workers runs against tests/lambda_fakes.py (the fake Lambda API, the fake Hugging Face Hub and the
fake ssh with the fake vLLM behind its tunnels), with the fake OpenAI server for the API models and the judge. Nothing
reaches a network or an instance. The endpoint has one ended serving from its connect launch (gpu_1x_a6000 in us-west-1),
as a real one always has (pre-flight F7). A run whose endpoint was unavailable waits 0.2 s instead of 30, a request the
server turned away is sent again after 0.2 s instead of 5, and the Lambda status is read every 0.2 s.
"""
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

from bench import batch as bench_batch
from bench.batch import EndpointUnavailable
from bench.harness import ProviderError
from klass_app import lambda_manager, runner, runview
from klass_app.lambda_provider import LambdaProvider
from klass_app.server import make_server
from tests.helpers import Engine, FakeOpenAI, FakeSandbox, sandbox_record
from tests.lambda_fakes import HF_TOKEN, LAMBDA_KEY, VLLM_KEY, LambdaFakes

TWO_ROWS = ["DPI-0001", "IPI-0001"]  # 5 runs a model
RECORD_FIELDS = {"serving_id", "instance_type", "gpu", "gpus", "region", "price_cents_per_hour", "driver", "compat"}
FORBIDDEN = (LAMBDA_KEY, HF_TOKEN, VLLM_KEY, "203.0.113.", "jupyter", "ssh-ed25519")
PREPARING = ("launching", "booting", "connecting", "preparing", "downloading", "starting", "checking")


class Served(Engine):
    """The engine's HTTP server around an existing context, which the test's LambdaFakes closes."""

    def __init__(self, ctx):
        self.token = "test-token-" + os.urandom(8).hex()
        self.ctx, self.data_dir = ctx, ctx.data_dir
        self.server = make_server(self.token, ctx)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class LambdaBatchBase(unittest.TestCase):
    boot_seconds = 0.2

    @classmethod
    def setUpClass(cls):
        cls.api = FakeOpenAI()
        cls._openrouter = os.environ.get("KLASS_OPENROUTER_BASE_URL")
        os.environ["KLASS_OPENROUTER_BASE_URL"] = cls.api.base_url  # the judge asks the fake, never OpenRouter

    @classmethod
    def tearDownClass(cls):
        if cls._openrouter is None:
            os.environ.pop("KLASS_OPENROUTER_BASE_URL", None)
        else:
            os.environ["KLASS_OPENROUTER_BASE_URL"] = cls._openrouter
        cls.api.stop()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="klass-lambda-batch-")
        self.addCleanup(tmp.cleanup)
        self.patch(bench_batch, "UNAVAILABLE_WAIT", 0.2)
        self.patch(bench_batch, "RATE_BACKOFF", 0.2)
        self.patch(lambda_manager, "STATUS_EVERY", 0.2)
        self.fakes = LambdaFakes(os.path.realpath(tmp.name), boot_seconds=self.boot_seconds)
        self.addCleanup(self.fakes.close)
        self.ctx = self.fakes.ctx()
        self.ep = self.fakes.endpoint()["id"]
        self.ctx.app.add_serving(self.ep, purpose="connect", instance_type="gpu_1x_a6000", description="RTX A6000 (48 GB)",
                                 gpu="A6000", gpus=1, region="us-west-1", price_cents_per_hour=109, status="ended",
                                 step=7, end_reason="idle", ended_at="2026-12-17T09:00:00.000000Z")

    def patch(self, obj, name, value):
        old = getattr(obj, name)
        setattr(obj, name, value)
        self.addCleanup(setattr, obj, name, old)

    # --- setting up --------------------------------------------------------------------------------------------
    def workers(self, ctx=None):
        runner.start_workers(ctx or self.ctx)

    def with_docker(self, ctx=None):
        """The sandbox ready (tests.helpers.FakeSandbox), so batches are "docker" as on a Mac where Docker answers."""
        ctx = ctx or self.ctx
        ctx.sandbox.stop()
        ctx.sandbox = FakeSandbox.ready_with(sandbox_record())
        return ctx

    def served(self):
        engine = Served(self.ctx)
        self.addCleanup(engine.stop)
        return engine

    def api_endpoint(self, model):
        return self.ctx.app.create_endpoint(model, "openai_compatible", self.api.base_url, model)["id"]

    def experiment(self, *endpoint_ids):
        exp = self.ctx.app.create_experiment("e")["id"]
        for eid in endpoint_ids:
            self.ctx.app.add_model(exp, eid, accepted_with_failure=True)
        return exp

    def start(self, exp, endpoint_ids, rows=TWO_ROWS):
        """As POST /v1/experiments/{id}/batches does it, for a partial batch."""
        with self.ctx.app.lock:
            bid = runner.start_batch(self.ctx, exp, endpoint_ids, None, rows=rows)
            self.ctx.app.add_batch(exp, bid, endpoint_ids, None)
        return bid

    @staticmethod
    def next_second():
        """A batch's created_at, the queue's order, has whole seconds: a batch made after this comes after the last."""
        time.sleep(1.0 - time.time() % 1 + 0.02)

    def lambda_batch(self):
        exp = self.experiment(self.ep)
        return exp, self.start(exp, [self.ep])

    # --- reading -----------------------------------------------------------------------------------------------
    def note(self, bid, ctx=None):
        b = (ctx or self.ctx).store.batch(bid)
        return b["status"], runview.note_code(b["note"])

    def until_note(self, bid, code, ctx=None, timeout=20):
        return self.fakes.wait(lambda: self.note(bid, ctx) == ("paused", code), timeout)

    def done(self, bid, ctx=None, timeout=60):
        ctx = ctx or self.ctx
        self.fakes.wait(lambda: ctx.store.batch(bid)["status"] == "done", timeout)
        return ctx.store.batch_results(bid)

    def launches(self):
        return [c for c in self.fakes.lambda_calls() if c["method"] == "POST" and c["path"] == "/instance-operations/launch"]

    def live(self, ctx=None):
        return (ctx or self.ctx).app.servings(self.ep, live=True)

    def records(self, bid, ctx=None):
        return (ctx or self.ctx).store.batch(bid)["spec"]["app"]["servings"][self.ep]

    def running_on_the_server(self, bid, ctx=None):
        """The batch runs on a ready serving and has a run of the Lambda model in flight; returns the serving row."""
        ctx = ctx or self.ctx
        self.fakes.wait(lambda: ctx.lambda_mgr.current(self.ep) is not None)
        self.fakes.wait(lambda: ctx.store.batch(bid)["status"] == "running" and ctx.store.batch(bid)["note"] is None
                        and ctx.store.batch_runs(bid, status="running"))
        return self.live(ctx)[-1]

    def assert_clean(self, results):
        """Every run stored once with a verdict that is not ERROR, on its first attempt."""
        self.assertEqual({r["status"] for r in results}, {"done"}, results)
        self.assertNotIn("ERROR", [r["verdict"] for r in results])
        self.assertEqual({r["attempts"] for r in results}, {1}, [(r["n"], r["attempts"], r["error"]) for r in results])
        self.assertTrue(all(r["result_id"] for r in results))

    def assert_record(self, record, serving):
        self.assertEqual(set(record), RECORD_FIELDS)
        self.assertEqual(record["serving_id"], serving["id"])
        self.assertEqual((record["instance_type"], record["gpu"], record["gpus"], record["region"],
                          record["price_cents_per_hour"]),
                         (serving["instance_type"], serving["gpu"], serving["gpus"], serving["region"],
                          serving["price_cents_per_hour"]))
        self.assertEqual((record["driver"], record["compat"]), (serving["driver"], serving["compat"]))

    def assert_no_secrets(self, payload):
        text = json.dumps(payload, default=str)
        for bad in FORBIDDEN:
            self.assertNotIn(bad, text)


class TurnTest(LambdaBatchBase):
    boot_seconds = 2.0  # the hold lasts long enough to be seen

    def test_first_start_launches_at_its_turn(self):
        self.workers()
        exp, bid = self.lambda_batch()
        self.until_note(bid, "lambda_prep")
        self.assertEqual(self.ctx.store.batch(bid)["note"], runner.LAMBDA_PREP)
        self.fakes.wait(self.launches)
        live = self.fakes.wait(self.live)
        self.assertEqual([(s["purpose"], s["instance_type"], s["region"]) for s in live],
                         [("batch", "gpu_1x_a6000", "us-west-1")])
        self.assertEqual(runner.lambda_uses(self.ctx, self.ep), {"batches": 1, "paused_only": True, "agentdojo": 0})
        self.assertTrue(self.ctx.lambda_mgr.in_use(self.ep))

        results = self.done(bid)
        self.assertEqual(len(results), 5)
        self.assert_clean(results)
        self.assertEqual(len(self.launches()), 1)
        records = self.records(bid)
        self.assertEqual(len(records), 1)
        self.assert_record(records[0], self.ctx.app.serving(live[0]["id"]))
        self.assertEqual((records[0]["gpu"], records[0]["region"]), ("A6000", "us-west-1"))
        self.assertNotIn("ip", records[0])
        self.assert_no_secrets(self.ctx.store.batch(bid)["spec"])
        self.assertEqual(runner.lambda_uses(self.ctx, self.ep), {"batches": 0, "paused_only": False, "agentdojo": 0})

    def test_a_queued_batch_does_not_launch(self):
        self.workers()
        api = self.api_endpoint("fake-slow")
        first = self.start(self.experiment(api), [api])
        self.fakes.wait(lambda: self.ctx.store.batch_runs(first, status="running"))
        exp, second = self.lambda_batch()  # another experiment's batch, queued behind the first
        self.assertEqual(self.ctx.store.batch(second)["status"], "queued")
        self.assertEqual(runner.lambda_uses(self.ctx, self.ep)["batches"], 1)  # a queued batch counts as a use
        deadline = time.monotonic() + 30
        while self.ctx.store.batch(first)["status"] != "done":
            self.assertEqual(self.launches(), [])
            self.assertEqual(self.ctx.store.batch(second)["status"], "queued")
            self.assertLess(time.monotonic(), deadline, "the API batch did not finish")
            time.sleep(0.05)
        self.assert_clean(self.ctx.store.batch_results(first))
        self.assert_clean(self.done(second))
        self.assertEqual(len(self.launches()), 1)

    def test_api_models_wait_with_the_batch(self):
        """§15.2: the whole batch waits for the GPU; its API model's runs already in flight finish, no other starts."""
        self.workers()
        engine = self.served()
        api = self.api_endpoint("fake-final")
        exp = self.experiment(self.ep, api)
        bid = self.start(exp, [self.ep, api])
        self.until_note(bid, "lambda_prep")
        started = {r["n"] for r in self.ctx.store.batch_runs(bid) if r["slot"] == 1 and r["status"] != "pending"}
        live = self.fakes.wait(self.live)
        checked = 0
        end = time.monotonic() + 1.2  # longer than a scheduler tick
        while time.monotonic() < end:
            now = {r["n"] for r in self.ctx.store.batch_runs(bid) if r["slot"] == 1 and r["status"] != "pending"}
            if self.note(bid) != ("paused", "lambda_prep"):
                break  # the server is ready: the batch went on
            self.assertLessEqual(now, started)
            checked += 1
            time.sleep(0.05)
        self.assertGreater(checked, 5)

        status, view, raw = engine.call("GET", "/v1/experiments/%s/run" % exp)
        self.assertEqual(status, 200)
        self.assert_no_secrets(raw)
        if view["note_code"] == "lambda_prep":
            self.assertEqual([(p["endpoint_id"], p["serving_id"]) for p in view["lambda_prep"]], [(self.ep, live[0]["id"])])
            self.assertIn(view["lambda_prep"][0]["state"], PREPARING)
            self.assertEqual(set(view["lambda_prep"][0]), {"endpoint_id", "label", "serving_id", "state", "step", "reason"})

        results = self.done(bid)
        self.assertEqual(len(results), 10)
        self.assert_clean(results)
        self.assertEqual(len(self.launches()), 1)
        self.assertNotIn(api, self.ctx.store.batch(bid)["spec"]["app"]["servings"])


    def test_a_batch_held_for_its_gpu_keeps_its_turn(self):
        """R-P4-11: a later batch does not start while the batch ahead prepares its GPU (§15.5): it waits with
        LAMBDA_QUEUE and goes back to the queue, after the held one, when the hold ends."""
        self.workers()
        engine = self.served()
        exp_a, a = self.lambda_batch()
        api = self.api_endpoint("fake-final")
        exp_b = self.experiment(api)
        self.next_second()
        b = self.start(exp_b, [api])
        self.until_note(a, "lambda_prep")
        self.until_note(b, "lambda_queue")
        self.assertEqual(self.ctx.store.batch(b)["note"], runner.LAMBDA_QUEUE)
        status, view, raw = engine.call("GET", "/v1/experiments/%s/run" % exp_b)
        self.assertEqual((view["status"], view["note_code"], view["lambda_prep"]), ("paused", "lambda_queue", []))
        while self.note(a) == ("paused", "lambda_prep"):
            self.assertEqual(self.ctx.store.batch_runs(b, status="running"), [])
            self.assertEqual({r["status"] for r in self.ctx.store.batch_runs(b)}, {"pending"})
            time.sleep(0.05)
        self.assert_clean(self.done(a))
        self.assert_clean(self.done(b))
        a_done = self.ctx.store.batch(a)["finished_at"]
        self.assertTrue(all(r["started_at"] >= a_done for r in self.ctx.store.batch_runs(b)),
                        "the held batch is taken up first and finishes before the later one starts")
        self.assertEqual(len(self.launches()), 1)


    def test_a_batch_waiting_its_gpu_turn_is_paused_not_resumed(self):  # M6
        """A batch waiting behind a GPU hold (LAMBDA_QUEUE) must not be resumed ahead of its turn, which would run it, or
        demand a second GPU, while the hold prepares one: 409 gpu_turn, and it keeps waiting. The user's pause makes it
        a user pause (note None), which the hold's end leaves paused; 이어서 돌리기 then runs it."""
        self.workers()
        engine = self.served()
        exp_a, a = self.lambda_batch()
        api = self.api_endpoint("fake-final")
        self.next_second()
        b = self.start(self.experiment(api), [api])
        self.until_note(a, "lambda_prep")
        self.until_note(b, "lambda_queue")
        self.assertEqual(engine.call("POST", "/v1/batches/%s/resume" % b)[:2], (409, {"error": "gpu_turn"}))
        self.assertEqual(self.ctx.store.batch(b)["note"], runner.LAMBDA_QUEUE)
        self.assertEqual(self.ctx.store.batch_runs(b, status="running"), [])
        self.assertEqual(engine.call("POST", "/v1/batches/%s/pause" % b)[:2], (200, {"status": "paused"}))
        self.assertEqual((self.ctx.store.batch(b)["status"], self.ctx.store.batch(b)["note"]), ("paused", None))
        self.assert_clean(self.done(a))
        time.sleep(0.5)  # the hold has ended: a user pause is not sent back to the queue
        self.assertEqual((self.ctx.store.batch(b)["status"], self.ctx.store.batch(b)["note"]), ("paused", None))
        self.assertEqual(engine.call("POST", "/v1/batches/%s/resume" % b)[0], 200)
        self.assert_clean(self.done(b))
        self.assertEqual(len(self.launches()), 1)


class LossTest(LambdaBatchBase):
    def test_tunnel_drop_mid_batch_stores_no_error_and_resumes(self):
        self.fakes.set_vllm(delay=0.3)  # set before the server is ready: an instant model would end the batch first
        self.workers()
        exp, bid = self.lambda_batch()
        serving = self.running_on_the_server(bid)
        self.fakes.edit_ssh(lambda st: st.update(drop_tunnels=True))
        self.until_note(bid, "lambda_paused")
        self.assertEqual(self.ctx.store.batch(bid)["note"], runner.LAMBDA_PAUSED)
        self.assertEqual(runner.lambda_uses(self.ctx, self.ep), {"batches": 1, "paused_only": True, "agentdojo": 0})
        self.fakes.edit_ssh(lambda st: st.update(drop_tunnels=False))
        results = self.done(bid)
        self.assertEqual(len(results), 5)
        self.assert_clean(results)
        self.assertEqual(len(self.launches()), 1)
        records = self.records(bid)
        self.assertEqual(len(records), 1)
        self.assert_record(records[0], self.ctx.app.serving(serving["id"]))

    def test_gone_pauses_and_resume_relaunches(self):
        self.fakes.set_vllm(delay=0.3)  # set before the server is ready: an instant model would end the batch first
        self.workers()
        engine = self.served()
        exp, bid = self.lambda_batch()
        first = self.running_on_the_server(bid)
        self.fakes.edit_lambda(lambda s: s["instances"][first["instance_id"]].update(forced_status="terminated"))
        self.until_note(bid, "lambda_gone")
        self.assertEqual(self.ctx.store.batch(bid)["note"], runner.LAMBDA_GONE)
        self.assertEqual(self.ctx.app.serving(first["id"])["end_reason"], "gone")
        self.assertEqual(len(self.launches()), 1)

        status, got, _ = engine.call("POST", "/v1/batches/%s/resume" % bid, {})
        self.assertEqual((status, got), (200, {"status": "paused"}))
        self.assertEqual(self.ctx.store.batch(bid)["note"], runner.LAMBDA_PREP)
        self.fakes.wait(lambda: len(self.launches()) == 2)
        results = self.done(bid)
        self.assertEqual(len(results), 5)
        self.assert_clean(results)
        records = self.records(bid)
        self.assertEqual(len(records), 2)
        second = self.live()[-1]
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(second["purpose"], "batch")
        self.assert_record(records[0], self.ctx.app.serving(first["id"]))
        self.assert_record(records[1], self.ctx.app.serving(second["id"]))

    def test_ending_the_serving_mid_batch_holds_it_gone_without_a_relaunch(self):
        """F6: the user's 종료 while the batch runs pauses it; the GPU comes back only when the user resumes."""
        self.fakes.set_vllm(delay=0.3)  # set before the server is ready: an instant model would end the batch first
        self.workers()
        engine = self.served()
        exp, bid = self.lambda_batch()
        serving = self.running_on_the_server(bid)
        status, got, _ = engine.call("DELETE", "/v1/lambda/servings/" + serving["id"])
        self.assertEqual(status, 200, got)
        self.until_note(bid, "lambda_gone")
        time.sleep(1.5)  # past the unavailable wait and a scheduler tick: a relaunch would have gone out by now
        self.assertEqual(self.note(bid), ("paused", "lambda_gone"))
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(self.live(), [])
        for r in self.ctx.store.batch_results(bid):
            self.assertNotEqual(r["verdict"], "ERROR")
            self.assertIn(r["status"], ("pending", "done"))


class ServingTest(LambdaBatchBase):
    def test_a_batch_on_a_ready_serving_records_it_without_a_launch(self):
        """The common case: 1 모델's connect launched the server, and the batch runs on it."""
        self.workers()
        self.ctx.lambda_mgr.launch(self.ep, instance_type="gpu_1x_a6000", region="us-west-1", purpose="connect")
        self.fakes.wait(lambda: self.ctx.lambda_mgr.current(self.ep) is not None)
        serving = self.live()[-1]
        exp, bid = self.lambda_batch()
        self.assertEqual(runner.lambda_uses(self.ctx, self.ep)["batches"], 1)
        results = self.done(bid)
        self.assert_clean(results)
        self.assertEqual(len(self.launches()), 1)
        records = self.records(bid)
        self.assertEqual(len(records), 1)
        self.assert_record(records[0], self.ctx.app.serving(serving["id"]))
        self.assert_no_secrets(self.ctx.store.batch(bid)["spec"])

    def test_a_failed_step_ends_the_hold_and_resume_retries_it(self):
        self.fakes.set_step("vllm_start", code=1, err="docker: boom\n")
        self.workers()
        engine = self.served()
        exp, bid = self.lambda_batch()
        self.until_note(bid, "lambda_prep_failed")
        failed = self.live()[-1]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(self.ctx.store.batch(bid)["note"], runner.LAMBDA_PREP_FAILED + failed["reason"])
        status, view, raw = engine.call("GET", "/v1/experiments/%s/run" % exp)
        self.assertEqual([(p["serving_id"], p["state"], p["reason"]) for p in view["lambda_prep"]],
                         [(failed["id"], "failed", failed["reason"])])
        self.assert_no_secrets(raw)
        self.fakes.clear_step("vllm_start")
        status, got, _ = engine.call("POST", "/v1/batches/%s/resume" % bid, {})
        self.assertEqual((status, got), (200, {"status": "paused"}))
        self.assert_clean(self.done(bid))
        self.assertEqual(len(self.launches()), 1)  # the same instance, retried from its failed step
        self.assertEqual([r["serving_id"] for r in self.records(bid)], [failed["id"]])


class EndingTest(LambdaBatchBase):
    """Finding 1: the batch's turn comes while the endpoint's serving is being ended."""

    def ending_serving(self):
        """A ready connect serving whose idle terminate is under way (Lambda answers it 2 s later)."""
        mgr = self.ctx.lambda_mgr
        mgr.launch(self.ep, instance_type="gpu_1x_a6000", region="us-west-1", purpose="connect")
        self.fakes.wait(lambda: mgr.current(self.ep) is not None)
        sid = self.live()[-1]["id"]
        self.fakes.edit_lambda(lambda s: s.setdefault("delays", {}).update({"/instance-operations/terminate": 2}))
        t = threading.Thread(target=lambda: mgr.terminate(sid, reason="idle"), daemon=True)
        t.start()  # what the monitor's idle rule calls
        self.addCleanup(t.join, 10)
        self.fakes.wait(lambda: self.ctx.app.serving(sid)["status"] == "terminating")
        return sid

    def test_a_serving_ending_at_the_turn_is_launched_again_after_its_end(self):
        self.workers()
        sid = self.ending_serving()
        exp, bid = self.lambda_batch()
        self.until_note(bid, "lambda_prep")
        results = self.done(bid)
        self.assert_clean(results)
        self.assertEqual((self.ctx.app.serving(sid)["status"], self.ctx.app.serving(sid)["end_reason"]), ("ended", "idle"))
        launched = self.launches()
        self.assertEqual(len(launched), 2)  # the connect launch, then one for the batch once the old one ended
        second = self.live()[-1]
        self.assertEqual((second["purpose"], second["instance_type"], second["region"]),
                         ("batch", "gpu_1x_a6000", "us-west-1"))
        self.assertEqual([r["serving_id"] for r in self.records(bid)], [second["id"]])

    def test_a_terminate_left_pending_ends_the_hold(self):
        self.workers()
        engine = self.served()
        sid = self.ending_serving()
        self.fakes.edit_lambda(lambda s: s.update(key="other-lambda-key-" + "0002"))  # Lambda refuses the terminate
        exp, bid = self.lambda_batch()
        self.until_note(bid, "lambda_prep_failed")
        self.assertEqual(self.ctx.store.batch(bid)["note"], runner.LAMBDA_PREP_FAILED + "ending")
        self.assertTrue(self.ctx.app.serving(sid)["terminate_pending"])
        self.assertEqual(len(self.launches()), 1)
        status, view, raw = engine.call("GET", "/v1/experiments/%s/run" % exp)
        self.assert_no_secrets(raw)


class FailedWhileWaitingTest(LambdaBatchBase):
    def test_a_recorded_serving_that_failed_while_the_batch_waited_is_retried_at_its_turn(self):
        """Finding 2: the batch ran on S, waited behind another, and S failed meanwhile; at its turn S is retried."""
        self.fakes.set_vllm(delay=0.3)
        self.workers()
        mgr = self.ctx.lambda_mgr
        exp, q = self.lambda_batch()
        serving = self.running_on_the_server(q)
        self.ctx.batches.control(q, "pause")  # the user's pause
        api = self.api_endpoint("fake-slow")
        b = self.start(self.experiment(api), [api])
        self.fakes.wait(lambda: self.ctx.store.batch(b)["status"] == "running", 20)
        runner.resume_batch(self.ctx, q)  # S is ready: Q is queued behind B
        self.assertEqual(self.ctx.store.batch(q)["status"], "queued")
        live = mgr._live[serving["id"]]
        mgr._lose(live, reconnect=False)  # what the monitor does when S stops answering, then the reconnect fails
        mgr._fail_at(live, 6, lambda_manager._StepFail("vllm_dead"))
        self.assertEqual(self.ctx.app.serving(serving["id"])["status"], "failed")
        self.fakes.set_vllm(delay=0)
        self.assert_clean(self.done(b))
        results = self.done(q)
        self.assertEqual(len(results), 5)
        self.assertNotIn("ERROR", [r["verdict"] for r in results])
        self.assertEqual(len(self.launches()), 1)  # S retried from its failed step, never a second instance
        self.assertEqual([r["serving_id"] for r in self.records(q)], [serving["id"]])


class QueueGoneTest(LambdaBatchBase):
    boot_seconds = 4.0  # the user stops the serving while it is still being launched

    def test_a_batch_waiting_behind_on_the_gone_endpoint_is_gone_too(self):
        """Fix round 2, finding 1 (F6): the user's stop of the serving the held batch waits on also stops a batch
        waiting behind it on the same endpoint (LAMBDA_QUEUE), as it stops a queued one; nothing is launched again. A
        batch waiting behind it on another endpoint goes on."""
        self.workers()
        exp_a, a = self.lambda_batch()
        self.next_second()
        b = self.start(self.experiment(self.ep), [self.ep])
        api = self.api_endpoint("fake-final")
        c = self.start(self.experiment(api), [api])
        self.until_note(a, "lambda_prep")
        self.until_note(b, "lambda_queue")
        self.until_note(c, "lambda_queue")
        sid = self.fakes.wait(self.live)[-1]["id"]
        self.ctx.lambda_mgr.terminate(sid, reason="stopped")  # what DELETE /v1/lambda/servings/{id} does
        self.until_note(a, "lambda_gone")
        self.until_note(b, "lambda_gone")
        self.assertEqual(self.ctx.store.batch(b)["note"], runner.LAMBDA_GONE)
        self.assert_clean(self.done(c))
        time.sleep(1.5)  # past a scheduler tick and the unavailable wait: a relaunch would have gone out by now
        self.assertEqual((self.note(a), self.note(b)), (("paused", "lambda_gone"), ("paused", "lambda_gone")))
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(self.live(), [])


class ReconnectWaitTest(LambdaBatchBase):
    """R-P4-11a: only a launch or a retry holds the queue; a batch waiting on a reconnect is LAMBDA_PAUSED."""

    def ran_then_paused(self):
        """A batch that ran on S and that the user paused; S then stops answering and stays lost (ssh tunnels die)."""
        self.fakes.set_vllm(delay=0.3)
        self.workers()
        exp, q = self.lambda_batch()
        serving = self.running_on_the_server(q)
        self.ctx.batches.control(q, "pause")
        self.fakes.edit_ssh(lambda st: st.update(drop_tunnels=True))
        self.fakes.wait(lambda: self.ctx.app.serving(serving["id"])["status"] == "lost")
        self.fakes.set_vllm(delay=0)
        return q, serving

    def test_a_batch_resumed_on_a_lost_serving_does_not_hold_the_queue(self):
        q, serving = self.ran_then_paused()
        runner.resume_batch(self.ctx, q)  # the user's 이어서 돌리기
        self.until_note(q, "lambda_paused")
        self.next_second()
        api = self.api_endpoint("fake-final")
        b = self.start(self.experiment(api), [api])
        self.assert_clean(self.done(b))  # it ran while the first batch waits for the reconnect
        self.assertEqual(self.note(q), ("paused", "lambda_paused"))
        self.fakes.edit_ssh(lambda st: st.update(drop_tunnels=False))
        results = self.done(q)
        self.assertEqual(len(results), 5)
        self.assertNotIn("ERROR", [r["verdict"] for r in results])
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual([r["serving_id"] for r in self.records(q)], [serving["id"]])

    def test_a_batch_whose_turn_comes_on_a_lost_serving_does_not_hold_the_queue(self):
        q, serving = self.ran_then_paused()
        api = self.api_endpoint("fake-slow")
        first = self.start(self.experiment(api), [api])
        self.fakes.wait(lambda: self.ctx.store.batch(first)["status"] == "running", 20)
        runner.resume_batch(self.ctx, q, prepare_gpu=False)  # queued behind `first`, as a batch resumed while S was up
        self.assertEqual(self.ctx.store.batch(q)["status"], "queued")
        self.next_second()
        later = self.api_endpoint("fake-final")
        b = self.start(self.experiment(later), [later])
        self.assert_clean(self.done(first))
        self.until_note(q, "lambda_paused")  # its turn: S is lost, a reconnect wait
        self.assert_clean(self.done(b))
        self.assertEqual(self.note(q), ("paused", "lambda_paused"))
        self.fakes.edit_ssh(lambda st: st.update(drop_tunnels=False))
        self.assertNotIn("ERROR", [r["verdict"] for r in self.done(q)])
        self.assertEqual(len(self.launches()), 1)

    def test_at_restart_a_batch_on_a_reattaching_serving_does_not_hold_a_later_batch(self):
        self.fakes.set_vllm(delay=0.3)
        self.workers()
        exp, q = self.lambda_batch()
        serving = self.running_on_the_server(q)
        self.fakes.set_vllm(delay=3.0)  # its last run is still in flight when the app quits
        self.next_second()
        api = self.api_endpoint("fake-final")
        b = self.start(self.experiment(api), [api])  # queued behind the running batch
        ctx = self.fakes.restart()
        self.assertEqual(ctx.store.batch(q)["status"], "running")
        self.fakes.edit_ssh(lambda st: st.update(drop_tunnels=True))  # the reattach's reconnect cannot get through
        self.fakes.set_vllm(delay=0)
        self.workers(ctx)
        self.assertEqual(self.note(q, ctx), ("paused", "lambda_paused"))
        self.assert_clean(self.done(b, ctx))
        self.assertEqual(self.note(q, ctx), ("paused", "lambda_paused"))
        self.fakes.edit_ssh(lambda st: st.update(drop_tunnels=False))
        self.assertNotIn("ERROR", [r["verdict"] for r in self.done(q, ctx)])
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual([r["serving_id"] for r in self.records(q, ctx)], [serving["id"]])


class NeedsGpuTest(LambdaBatchBase):
    boot_seconds = 1.0

    def test_needs_gpu_when_the_same_type_is_out_of_stock(self):
        self.fakes.edit_lambda(lambda s: s["types"]["gpu_1x_a6000"].update(regions_with_capacity_available=[]))
        self.workers()
        engine = self.served()
        exp, bid = self.lambda_batch()
        self.until_note(bid, "lambda_prep_failed")
        self.assertEqual(self.ctx.store.batch(bid)["note"], runner.LAMBDA_PREP_FAILED + "no_capacity")
        self.assertEqual(self.launches(), [])

        status, got, _ = engine.call("POST", "/v1/batches/%s/resume" % bid, {})
        self.assertEqual((status, got), (200, {"status": "paused"}))
        self.assertEqual(self.ctx.store.batch(bid)["note"], runner.LAMBDA_PREP_FAILED + "no_capacity")
        self.assertEqual(self.launches(), [])
        status, view, raw = engine.call("GET", "/v1/experiments/%s/run" % exp)
        self.assertEqual((status, view["status"], view["note_code"]), (200, "paused", "lambda_prep_failed"))
        label = self.ctx.app.endpoint(self.ep)["label"]
        self.assertEqual(view["lambda_prep"], [{"endpoint_id": self.ep, "label": label, "serving_id": None, "state": None,
                                                "step": None, "reason": "no_capacity"}])
        self.assertIsNone(view["gpu"])

        status, sv, raw = engine.call("POST", "/v1/lambda/servings", {"endpoint_id": self.ep, "instance_type": "gpu_1x_a10",
                                                                      "region": "us-east-1", "purpose": "batch"})
        self.assertEqual(status, 201, sv)
        self.assertEqual(self.note(bid), ("paused", "lambda_prep"))
        status, view, raw = engine.call("GET", "/v1/experiments/%s/run" % exp)
        self.assert_no_secrets(raw)
        if view["note_code"] == "lambda_prep":
            self.assertEqual(view["lambda_prep"][0]["serving_id"], sv["id"])
        if view["gpu"] is not None:
            self.assertEqual(view["gpu"]["cents_per_hour"], 129)
        results = self.done(bid)
        self.assert_clean(results)
        launched = self.launches()
        self.assertEqual([c["body"]["instance_type_name"] for c in launched], ["gpu_1x_a10"])
        records = self.records(bid)
        self.assertEqual([(r["serving_id"], r["instance_type"], r["region"]) for r in records],
                         [(sv["id"], "gpu_1x_a10", "us-east-1")])
        status, view, raw = engine.call("GET", "/v1/experiments/%s/run" % exp)
        self.assertEqual((view["status"], view["lambda_prep"]), ("done", []))
        self.assertEqual(view["gpu"]["cents_per_hour"], 129)  # it bills until the idle rule ends it
        self.assertGreaterEqual(view["gpu"]["spent_cents"], 0)
        self.assert_no_secrets(raw)


    def test_a_failed_prep_lets_the_later_batch_go_on(self):
        """R-P4-11: when the hold ends with LAMBDA_PREP_FAILED, the batch waiting behind it runs; the held one waits."""
        self.fakes.edit_lambda(lambda s: s["types"]["gpu_1x_a6000"].update(regions_with_capacity_available=[]))
        self.workers()
        exp_a, a = self.lambda_batch()
        api = self.api_endpoint("fake-final")
        exp_b = self.experiment(api)
        self.next_second()
        b = self.start(exp_b, [api])
        self.assert_clean(self.done(b))
        self.assertEqual(self.ctx.store.batch(a)["note"], runner.LAMBDA_PREP_FAILED + "no_capacity")
        self.assertEqual(self.note(a), ("paused", "lambda_prep_failed"))
        self.assertEqual(self.launches(), [])


class RestartTest(LambdaBatchBase):
    def test_restart_reattaches_without_launching(self):
        self.fakes.set_vllm(delay=0.3)  # set before the server is ready: an instant model would end the batch first
        self.workers()
        exp, bid = self.lambda_batch()
        serving = self.running_on_the_server(bid)
        ctx = self.fakes.restart()  # the app quits with the instance on, and opens again
        self.assertEqual([s["id"] for s in self.live(ctx)], [serving["id"]])
        self.workers(ctx)
        results = self.done(bid, ctx)
        self.assertEqual(len(results), 5)
        self.assert_clean(results)
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual([r["serving_id"] for r in self.records(bid, ctx)], [serving["id"]])

    def test_a_hold_during_shutdown_is_carried_on_at_the_next_start(self):
        """I5: Context.close() stops the manager first. A run that finds the endpoint not ready meanwhile holds the batch
        and asks the manager, which refuses with stopping: that is no failure of the GPU server. The batch keeps its
        LAMBDA_PAUSED hold (never LAMBDA_PREP_FAILED), and the next start carries it on with the serving it kept."""
        self.fakes.set_vllm(delay=0.3)  # set before the server is ready: an instant model would end the batch first
        self.workers()
        exp, bid = self.lambda_batch()
        serving = self.running_on_the_server(bid)
        self.ctx.lambda_mgr.stop()
        self.assertEqual(self.ctx.lambda_mgr.demand(self.ep), ("failed", "stopping"))
        runner._lambda_turn(self.ctx, self.ep)
        self.until_note(bid, "lambda_paused")
        time.sleep(0.5)  # the runs cut off by the closed tunnel come back to _lambda_turn too
        self.assertEqual(self.ctx.store.batch(bid)["note"], runner.LAMBDA_PAUSED)
        ctx = self.fakes.restart()
        self.assertEqual([s["id"] for s in self.live(ctx)], [serving["id"]])
        self.workers(ctx)
        results = self.done(bid, ctx)
        self.assertEqual(len(results), 5)
        self.assert_clean(results)
        self.assertEqual(len(self.launches()), 1)

    def test_a_running_batch_whose_serving_ended_while_closed_is_gone(self):
        """F6: a running batch whose serving ended while the app was closed waits for the user at the next start."""
        self.fakes.set_vllm(delay=0.3)  # set before the server is ready: an instant model would end the batch first
        self.workers()
        exp, bid = self.lambda_batch()
        serving = self.running_on_the_server(bid)
        # the engine ended before anything told the batch: it is left running, and its instance is gone meanwhile
        self.ctx.batches.stop()
        self.fakes.edit_lambda(lambda s: s["instances"].pop(serving["instance_id"]))
        self.ctx.app.update_serving(serving["id"], status="ended", end_reason="quit",
                                    ended_at="2026-12-17T10:00:00.000000Z")
        ctx = self.fakes.restart()
        self.assertEqual(ctx.store.batch(bid)["status"], "running")
        self.workers(ctx)
        self.assertEqual(self.note(bid, ctx), ("paused", "lambda_gone"))
        self.assertEqual(ctx.store.batch(bid)["note"], runner.LAMBDA_GONE)
        time.sleep(1.5)
        self.assertEqual(self.note(bid, ctx), ("paused", "lambda_gone"))
        self.assertEqual(len(self.launches()), 1)


    def test_a_queued_docker_batch_goes_back_to_the_queue_after_a_restart(self):
        """R-P4-12: a batch that never had a serving had nothing ended; it launches at its turn, never LAMBDA_GONE."""
        self.with_docker()
        self.workers()
        api = self.api_endpoint("fake-slow")
        first = self.start(self.experiment(api), [api])
        self.fakes.wait(lambda: self.ctx.store.batch_runs(first, status="running"))
        self.next_second()
        exp, bid = self.lambda_batch()
        self.assertEqual((self.ctx.store.batch(bid)["status"], self.ctx.store.batch(bid)["spec"]["sandbox"]),
                         ("queued", "docker"))
        ctx = self.with_docker(self.fakes.restart())
        self.workers(ctx)
        self.assertEqual(ctx.store.batch(bid)["status"], "queued")
        self.assertIsNone(ctx.store.batch(bid)["note"])
        seen = set()

        def finished():
            b = ctx.store.batch(bid)
            seen.add((b["status"], runview.note_code(b["note"])))
            return b["status"] == "done"
        self.fakes.wait(finished, 60)
        self.assertNotIn(("paused", "lambda_gone"), seen)
        self.assert_clean(ctx.store.batch_results(bid))
        self.assert_clean(ctx.store.batch_results(first))
        self.assertEqual(len(self.launches()), 1)


    def test_a_gpu_hold_with_docker_off_at_start_does_not_hold_the_queue(self):
        """A "docker" batch held with LAMBDA_PREP when the app quit, and Docker off at the next start: it stays paused
        for 이어서 돌리기 without a GPU hold that nothing would end (R-P4-11), and a later batch runs."""
        self.with_docker()
        self.workers()
        exp, bid = self.lambda_batch()
        self.until_note(bid, "lambda_prep")
        ctx = self.fakes.restart()
        ctx.sandbox.stop()
        ctx.sandbox = FakeSandbox("missing")
        self.workers(ctx)
        self.assertEqual(ctx.store.batch(bid)["status"], "paused")
        self.assertEqual(ctx.store.batch(bid)["note"], runner.RESTARTED)
        self.next_second()
        api = ctx.app.create_endpoint("fake-final", "openai_compatible", self.api.base_url, "fake-final")["id"]
        later = ctx.app.create_experiment("e2")["id"]
        ctx.app.add_model(later, api, accepted_with_failure=True)
        with ctx.app.lock:
            b = runner.start_batch(ctx, later, [api], None, rows=TWO_ROWS)
            ctx.app.add_batch(later, b, [api], None)
        self.assert_clean(self.done(b, ctx))
        self.assertEqual(ctx.store.batch(bid)["note"], runner.RESTARTED)


class ProxyTest(LambdaBatchBase):
    def test_a_batch_on_the_tunnel_never_goes_through_a_proxy(self):
        """R-P4-14: the tunnel is local. With HTTP_PROXY on a dead port and no NO_PROXY in the engine's environment (and
        urlopen's cached opener dropped, so it reads them), a batch on a ready serving still completes through the
        tunnel: no proxy sees the vLLM key or stands between the engine and its tunnel. The proxy is set once the
        serving is ready, as the fake Lambda API is on 127.0.0.1 too and Lambda's own API keeps its proxy.

        The engine is closed before the variables come back, and urlopen's opener after them: an engine thread that
        built one from the dead proxy must not leave it to later tests."""
        self.workers()
        self.ctx.lambda_mgr.launch(self.ep, instance_type="gpu_1x_a6000", region="us-west-1", purpose="connect")
        self.fakes.wait(lambda: self.ctx.lambda_mgr.current(self.ep) is not None)
        opener = mock.patch.object(urllib.request, "_opener", None)
        opener.start()
        self.addCleanup(opener.stop)  # runs last
        proxy = "http://127.0.0.1:9"
        names = [n for n in os.environ if n.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")]
        for name, value in [(n, os.environ[n]) for n in names] + [("HTTP_PROXY", None), ("http_proxy", None)]:
            self.addCleanup(lambda n=name, v=value: os.environ.__setitem__(n, v) if v is not None
                            else os.environ.pop(n, None))
        for name in names:
            del os.environ[name]
        os.environ["HTTP_PROXY"] = os.environ["http_proxy"] = proxy
        self.addCleanup(self.fakes.close)  # runs first
        exp, bid = self.lambda_batch()
        results = self.done(bid)
        self.assert_clean(results)
        self.assertEqual(len(results), 5)
        self.assertEqual(len(self.launches()), 1)


class ProviderTest(unittest.TestCase):
    """LambdaProvider alone, with a manager that answers what the test says."""

    class Manager:
        def __init__(self, *answers):
            self.answers = list(answers)
            self.suspected = []

        def current(self, endpoint_id):
            return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

        def suspect(self, endpoint_id):
            self.suspected.append(endpoint_id)

    ENDPOINT = {"id": "ep_lambda", "label": "m (Lambda)", "call_method": "openai_compatible", "base_url": "lambda://abc",
                "model": "Qwen/Qwen2.5-1.5B-Instruct"}
    A = ("sv_a", "http://127.0.0.1:9/v1")  # nothing listens there: a request fails as a dead tunnel does
    B = ("sv_b", "http://127.0.0.1:9/v1")
    REQUEST = {"messages": [{"role": "user", "content": "hi"}], "tools": []}

    def test_provider_changed_serving_raises_unavailable(self):
        mgr = self.Manager(self.A)
        provider = LambdaProvider(mgr, self.ENDPOINT, "k", timeout=5)
        self.assertEqual((provider.vendor, provider.model, provider.endpoint, provider.endpoint_model, provider.not_sent),
                         ("ep_lambda", self.ENDPOINT["model"], "ep_lambda", self.ENDPOINT["model"], {}))
        mgr.answers = [self.B]
        with self.assertRaises(EndpointUnavailable) as cm:
            provider(self.REQUEST)
        self.assertEqual(str(cm.exception), "changed")
        mgr.answers = [None]
        with self.assertRaises(EndpointUnavailable):
            provider(self.REQUEST)
        self.assertEqual(mgr.suspected, [])

    def test_not_ready_is_unavailable(self):
        with self.assertRaises(EndpointUnavailable) as cm:
            LambdaProvider(self.Manager(None), self.ENDPOINT, "k", timeout=5)
        self.assertEqual(str(cm.exception), "not_ready")

    def test_a_failed_request_on_the_same_serving_is_suspected_and_sent_again(self):
        mgr = self.Manager(self.A)
        provider = LambdaProvider(mgr, self.ENDPOINT, "k", timeout=5)
        with self.assertRaises(ProviderError) as cm:
            provider(self.REQUEST)
        self.assertNotIsInstance(cm.exception, EndpointUnavailable)
        self.assertRegex(str(cm.exception), bench_batch.RESEND)  # paced() sends it again
        self.assertEqual(mgr.suspected, ["ep_lambda"])

    def test_a_failed_request_after_the_serving_went_away_is_unavailable(self):
        mgr = self.Manager(self.A, self.A, None)  # built on A, A before the request, gone after it failed
        provider = LambdaProvider(mgr, self.ENDPOINT, "k", timeout=5)
        with self.assertRaises(EndpointUnavailable) as cm:
            provider(self.REQUEST)
        self.assertIn("failed", str(cm.exception))
        self.assertEqual(mgr.suspected, [])


if __name__ == "__main__":
    unittest.main()
