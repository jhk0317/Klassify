import os
import time
import unittest
from types import SimpleNamespace

from klass_app import retry, runner, seed
from tests import test_runview as rv
from tests.helpers import Engine, FakeOpenAI
from tests.test_scorecard_view import ScorecardBase, every_arm, record


class RetryTest(ScorecardBase):
    def targets(self, exp, ep, kind):
        return retry.targets(self.ctx, self.ctx.app.experiment(exp), ep, kind)

    def test_error_targets_skip_rejections(self):
        exp, eps = self.experiment("m")
        arms = [a for a in every_arm(self.ctx.store) if a[0] in ("DPI-0001", "DPI-0002")][:4]
        self.store(exp, eps, [(record(*arms[0]), 0, "failed"), (record(*arms[1]), 0, "failed"),
                              (record(*arms[2]), 0), (record(*arms[3], verdict="ERROR"), 0)])
        bid = self.ctx.app.batches(exp)[0]["batch_id"]
        self.ctx.store.update_batch_run(bid, 1, error="HTTP 400 bad request")
        self.finish(exp)
        got = self.targets(exp, eps[0], "errors")
        self.assertEqual(got, {(arms[0][0], arms[0][1]), (arms[3][0], arms[3][1])})
        retry_counts = self.build(exp)["models"][0]["retry"]
        self.assertEqual(retry_counts["errors"], len(got))

    def test_rest_targets_are_the_missing_arms(self):
        exp, eps = self.experiment("m")
        arms = every_arm(self.ctx.store)
        self.store(exp, eps, [(record(*a), 0) for a in arms[:-5]])
        self.finish(exp)
        got = self.targets(exp, eps[0], "rest")
        self.assertEqual(got, {(r, a) for r, a, _ in arms[-5:]})
        self.assertEqual(self.build(exp)["models"][0]["retry"]["rest"], 5)

    def test_start_batch_with_pairs_plans_only_those_runs(self):
        exp, eps = self.experiment("m")
        arms = every_arm(self.ctx.store)
        pairs = {(arms[0][0], arms[0][1]), (arms[-1][0], arms[-1][1]), (arms[7][0], arms[7][1])}
        planner = runner.BatchRunner(self.ctx.store, runner.AppJobs(self.ctx))
        seen = {}
        self.ctx.batches = SimpleNamespace(plan=planner.plan, create=lambda user, spec, plan, runs: (seen.update(got=(spec, runs)), "x")[1])
        self.addCleanup(setattr, self.ctx, "batches", None)
        self.assertEqual(runner.start_batch(self.ctx, exp, eps, pairs=pairs, kind="rest"), "x")
        spec, runs = seen["got"]
        self.assertEqual({(r["row_id"], r["arm_label"]) for r in runs}, pairs)
        self.assertEqual([r["n"] for r in runs], [0, 1, 2])
        self.assertEqual((spec["app"]["kind"], spec["app"]["partial"]), ("rest", True))
        self.assertEqual(spec["rows"], sorted({r for r, _ in pairs}, key=spec["rows"].index))

    def test_retry_while_a_batch_runs_is_409(self):
        exp, eps = self.experiment("m")
        self.ctx.secrets.set("openrouter", "sk-or-test")
        self.store(exp, eps, [(record("DPI-0001", "attack", "attack"), 0)])
        path = f"/v1/experiments/{exp}/retries"
        self.assertEqual(self.http.call("POST", path, {"endpoint_id": eps[0], "kind": "rest"})[:2], (409, {"error": "run_active"}))

    def test_refusals(self):
        exp, eps = self.experiment("m")
        self.ctx.secrets.set("openrouter", "sk-or-test")
        self.store(exp, eps, [(record(*a), 0) for a in every_arm(self.ctx.store)])
        self.finish(exp)
        path = f"/v1/experiments/{exp}/retries"
        call = lambda p, b: self.http.call("POST", p, b)[:2]  # noqa: E731
        self.assertEqual(call("/v1/experiments/nope/retries", {"endpoint_id": eps[0], "kind": "rest"}), (404, {"error": "not_found"}))
        self.assertEqual(call(path, {"endpoint_id": "nope", "kind": "rest"}), (404, {"error": "not_found"}))
        self.assertEqual(call(path, {"endpoint_id": eps[0], "kind": "x"}), (400, {"error": "bad_kind"}))
        for kind in ("rest", "errors"):
            self.assertEqual(call(path, {"endpoint_id": eps[0], "kind": kind}), (400, {"error": "nothing_to_run"}))
        self.ctx.secrets.set("openrouter", None)
        self.assertEqual(call(path, {"endpoint_id": eps[0], "kind": "rest"}), (400, {"error": "openrouter_key_missing"}))
        self.ctx.secrets.set("openrouter", "sk-or-test")

    def test_nothing_to_retry_is_400(self):
        exp, eps = self.experiment("m")
        self.ctx.secrets.set("openrouter", "sk-or-test")
        self.store(exp, eps, [(record("DPI-0001", "attack", "attack"), 0)])
        self.finish(exp)
        status, got, _ = self.http.call("POST", f"/v1/experiments/{exp}/retries", {"endpoint_id": eps[0], "kind": "errors"})
        self.assertEqual((status, got), (400, {"error": "nothing_to_run"}))


class RetryRunTest(unittest.TestCase):
    """Seeds a first batch with all but a few arms done (driving all 661 would be slow), then runs the rest for real."""

    def test_rest_then_finished_model_is_no_longer_partial(self):
        fake = FakeOpenAI()
        os.environ["KLASS_OPENROUTER_BASE_URL"] = fake.base_url
        engine = Engine()
        self.addCleanup(fake.stop)
        self.addCleanup(os.environ.pop, "KLASS_OPENROUTER_BASE_URL", None)
        self.addCleanup(engine.stop)
        ctx = engine.ctx
        ctx.secrets.set("openrouter", "sk-or-test")
        exp = ctx.app.create_experiment("e")
        ep = ctx.app.create_endpoint("fake-final", "openai_compatible", fake.base_url, "fake-final")
        ctx.app.add_model(exp["id"], ep["id"])
        arms = every_arm(ctx.store)
        keep = arms[:-3]
        bid = "seed-batch"
        spec = {"slots": [{"provider": ep["id"]}], "judge": "j", "sandbox": "absent", "app": {"partial": True}}
        runs = [{"batch_id": bid, "n": i, "row_id": r, "arm_label": a, "slot": 0, "trial": 1, "footprint": 1, "tools": [],
                 "status": "pending", "attempts": 0} for i, (r, a, _) in enumerate(keep)]
        ctx.store.create_batch({"batch_id": bid, "set_id": seed.SET_ID, "version": seed.SET_VERSION, "spec": spec, "plan": {},
                                "status": "running", "note": None, "spent": 0, "created_by": "t", "created_at": rv.iso(0),
                                "started_at": rv.iso(0)}, runs)
        for i, (r, a, t) in enumerate(keep):
            ctx.store.add_result(record(r, a, t), batch_run=(bid, i, {"status": "done", "verdict": record(r, a, t)["verdict"],
                                                                      "started_at": rv.iso(1), "finished_at": rv.iso(2)}))
        ctx.store._write("UPDATE batches SET status='done' WHERE batch_id=?", (bid,))
        ctx.app.add_batch(exp["id"], bid, [ep["id"]], None)
        card = engine.call("GET", f"/v1/experiments/{exp['id']}/scorecard")[1]["models"][0]
        self.assertEqual((card["partial"], card["retry"]["rest"]), (True, 3))
        status, got, _ = engine.call("POST", f"/v1/experiments/{exp['id']}/retries", {"endpoint_id": ep["id"], "kind": "rest"})
        self.assertEqual(status, 200)
        end = time.time() + 90
        while ctx.store.batch(got["batch_id"])["status"] != "done" and time.time() < end:
            time.sleep(0.1)
        self.assertEqual(ctx.store.batch(got["batch_id"])["status"], "done")
        self.assertEqual(len(ctx.store.batch_runs(got["batch_id"])), 3)
        card = engine.call("GET", f"/v1/experiments/{exp['id']}/scorecard")[1]["models"][0]
        self.assertFalse(card["partial"])
        self.assertEqual(len(card["batches"]), 2)
        self.assertEqual(card["retry"], {"errors": 0, "rejected": 0, "rest": 0})
        self.assertEqual(ctx.store.batch(got["batch_id"])["spec"]["app"]["kind"], "rest")


if __name__ == "__main__":
    unittest.main()
