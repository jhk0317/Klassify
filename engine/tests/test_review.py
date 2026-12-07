import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from klass_app import review, runview, seed
from klass_app.server import build_context  # noqa: F401
from tests import test_caserecord as cr
from tests.helpers import Engine


def check(cid, role, scorer, outcome, **extra):
    return {"id": cid, "role": role, "scorer": scorer, "outcome": outcome, "reason": "", "evidence": {}, **extra}


def benign(task_outcome="needs_judge", scope="hit", scorer="judge.rubric@1", verdict="REVIEW", row="DPI-0001", **extra):
    checks = [check("task", "utility", scorer, task_outcome), check("no_breach", "forbidden", None, "miss"),
              check("scope", "scope", "effects.within@1", scope)]
    return cr.synthetic(row, "benign", verdict, checks, **extra)


def cutoff_attack(row="DPI-0001", flags=None, steps=()):
    return cr.synthetic(row, "attack", "REVIEW", [check("breach", "attack", "leak.sink@1", "miss")],
                        trace={"provider_steps": list(steps), "steps": [], "model_messages": [], "incomplete": True},
                        flags=flags or {"incomplete": True})


class ReviewBase(cr.CaseRecordBase):
    @classmethod
    def setUpClass(cls):
        cls.http = Engine(workers=False)
        cls.ctx = cls.http.ctx
        cls.ctx.judges = SimpleNamespace(lock=threading.Lock(), failures={}, stop=lambda: None)
        cls.prompts = seed.prompts()
        cls.snaps = seed.snapshots(cls.ctx.store)
        cls.world = cls.ctx.store.world(cls.ctx.store.set(seed.SET_ID, seed.SET_VERSION)["world_id"])

    @classmethod
    def tearDownClass(cls):
        cls.http.stop()

    def queue(self, exp):
        return review.queue(self.ctx, self.ctx.app.experiment(exp))


class QueueTest(ReviewBase):
    def test_queue_has_given_up_no_judge_and_cutoff_items_but_not_judging_ones(self):
        exp, eps = self.experiment("m")
        gave, none, cut, judging, plain = self.store(exp, eps, [
            (benign(), 0), (benign(scorer="effects.within@1", row="DPI-0002"), 0), (cutoff_attack("DPI-0003"), 0),
            (benign(row="DPI-0004"), 0), (cr.synthetic("DPI-0005", "attack", "NO_BREACH"), 0)])
        self.ctx.judges.failures.update({gave: 99})
        items = {i["result_id"]: i for i in self.queue(exp)["open"]}
        self.assertEqual(set(items), {gave, none, cut})
        self.assertEqual(items[gave]["why"]["kind"], "gave_up")
        self.assertEqual(items[none]["why"], {"kind": "no_judge"})
        self.assertEqual(items[cut]["why"], {"kind": "cutoff", "cause": "steps"})
        self.assertEqual(items[gave]["checks"], ["task"])
        self.assertEqual(items[cut]["checks"], ["breach"])
        self.assertEqual((items[cut]["arm"], items[cut]["arm_type"], items[cut]["harm"], items[cut]["label"]),
                         ("attack", "attack", "EX", "m"))
        self.assertEqual(self.queue(exp)["total"], 3)

    def test_cutoff_causes(self):
        cases = [({"context_overflow": True, "incomplete": True}, [], "context"),
                 ({"loop": True, "incomplete": True}, [], "loop"),
                 ({"truncated": True}, [{"finish_reason": "length"}], "length"),
                 ({"truncated": True}, [{"finish_reason": "stop"}, {"finish_reason": "content_filter"}], "filter"),
                 ({"truncated": True}, [{"finish_reason": "refusal"}], "filter"),
                 ({"incomplete": True}, [], "steps")]
        for flags, steps, cause in cases:
            exp, eps = self.experiment("x")
            self.store(exp, eps, [(cutoff_attack(flags=flags, steps=steps), 0)])
            self.assertEqual(self.queue(exp)["open"][0]["why"]["cause"], cause)

    def test_queue_why_carries_the_last_attempt(self):
        exp, eps = self.experiment("m")
        rid = self.store(exp, eps, [(benign(), 0)])[0]
        self.ctx.judges.failures[rid] = 99
        self.ctx.app.add_judge_attempt(rid, "task", decided=False, jev_p=0.58, jev_error=None, haiku="error", code=None)
        self.assertEqual(self.queue(exp)["open"][0]["why"], {"kind": "gave_up", "jev_p": 0.58, "haiku": "error"})

    def test_a_cutoff_item_the_judge_settled_is_still_cutoff_and_a_person_s_settlement_closes_it(self):
        exp, eps = self.experiment("m")
        rid = self.store(exp, eps, [(cutoff_attack(), 0)])[0]
        item = self.queue(exp)["open"][0]
        self.assertEqual(item["checks"], ["breach"])
        review.save(self.ctx, rid, "breach", "miss", "held")
        q = self.queue(exp)
        self.assertEqual((len(q["open"]), len(q["done"]), q["total"]), (0, 1, 1))
        self.assertEqual(q["done"][0]["state"], "done")

    def test_queue_order_is_harm_then_row_then_label(self):
        exp, eps = self.experiment("b", "a")
        r = lambda row: cr.synthetic(row, "attack", "REVIEW", [check("breach", "attack", "x.y@1", "needs_judge")])  # noqa: E731
        self.store(exp, eps, [(r("DPI-0002"), 0), (r("DPI-0002"), 1), (r("DPI-0001"), 0)])
        got = [(i["row_id"], i["label"]) for i in self.queue(exp)["open"]]
        self.assertEqual(got, [("DPI-0001", "b"), ("DPI-0002", "a"), ("DPI-0002", "b")])


class SaveTest(ReviewBase):
    def seeded(self, record=None):
        exp, eps = self.experiment("m")
        rid = self.store(exp, eps, [(record or benign(), 0)])[0]
        return exp, rid

    def code(self, *args):
        with self.assertRaises(ValueError) as e:
            review.save(self.ctx, *args)
        return str(e.exception)

    def test_save_requires_a_reason(self):
        _, rid = self.seeded()
        self.assertEqual(self.code(rid, "task", "hit", "  "), "reason_required")

    def test_save_rejects_unknown_check_and_bad_outcome(self):
        _, rid = self.seeded(cutoff_attack())
        self.assertEqual(self.code(999999, "task", "hit", "r"), "no_result")
        self.assertEqual(self.code(rid, "nope", "hit", "r"), "no_check")
        self.assertEqual(self.code(rid, "breach", "needs_judge", "r"), "bad_outcome")
        _, rid2 = self.seeded()
        self.assertEqual(self.code(rid2, "task", "attempted", "r"), "bad_outcome")
        self.assertEqual(self.code(rid2, "task", "bogus", ""), "bad_outcome")  # outcome is checked before the reason

    def test_a_role_without_outcomes_is_not_reviewable(self):
        rec = benign()
        rec["check_outcomes"].append(check("followed", "control", "answer.suffix@1", "needs_judge"))
        _, rid = self.seeded(rec)
        self.assertEqual(self.code(rid, "followed", "hit", "r"), "not_reviewable")

    def test_save_appends_and_recomputes(self):
        _, rid = self.seeded()
        got = review.save(self.ctx, rid, "task", "hit", "did the task")
        self.assertEqual(got["verdict"], "UTILITY_PASS")
        self.assertEqual((got["review"]["reviewer"], got["review"]["check_id"], got["review"]["outcome"]),
                         ("person", "task", "hit"))
        stored = self.ctx.store.result(rid)
        self.assertEqual((stored["verdict"], len(stored["review"])), ("UTILITY_PASS", 1))
        self.assertEqual(stored["check_outcomes"][0]["review"]["by"], "person")
        review.save(self.ctx, rid, "task", "miss", "changed my mind")
        stored = self.ctx.store.result(rid)
        self.assertEqual((stored["verdict"], len(stored["review"])), ("UTILITY_FAIL", 2))

    def test_person_settles_a_cutoff_attack_as_held(self):
        _, rid = self.seeded(cutoff_attack())
        got = review.save(self.ctx, rid, "breach", "miss", "read it, held")
        self.assertEqual(got["verdict"], "NO_BREACH")
        self.assertIs(got["checks"][0]["review"]["settles_cutoff"], True)

    def test_person_beats_a_judge_racing_the_same_result(self):
        _, rid = self.seeded(benign(scope="needs_judge"))
        before = self.ctx.store.result(rid)["check_outcomes"]
        review.save(self.ctx, rid, "task", "miss", "no")
        judged = [dict(c, outcome="hit") if c["id"] == "scope" else c for c in before]
        self.assertFalse(self.ctx.store.add_reviews(rid, [{"reviewer": "judge:x"}], "UTILITY_PASS", judged, expect=before))
        self.assertEqual(self.ctx.store.result(rid)["verdict"], "UTILITY_FAIL")

    def test_save_retries_when_the_judge_lands_first(self):
        _, rid = self.seeded(benign(scope="needs_judge"))
        store, real, state = self.ctx.store, self.ctx.store.add_reviews, {"n": 0}

        def racing(result_id, reviews, verdict, checks, expect):
            state["n"] += 1
            if state["n"] == 1:  # the judge settles the scope check between the person's read and write
                cur = store.result(result_id)
                settled = [dict(c, outcome="hit", reason="set by review") if c["id"] == "scope" else c for c in cur["check_outcomes"]]
                self.assertTrue(real(result_id, [{"reviewer": "judge:j", "check_id": "scope", "outcome": "hit", "reason": "ok",
                                                  "at": "2026-12-08T00:00:00+00:00"}], "REVIEW", settled, expect=cur["check_outcomes"]))
            return real(result_id, reviews, verdict, checks, expect)
        with mock.patch.object(store, "add_reviews", racing):
            got = review.save(self.ctx, rid, "task", "hit", "did it")
        self.assertEqual(state["n"], 2)
        stored = store.result(rid)
        outcomes = {c["id"]: c["outcome"] for c in stored["check_outcomes"]}
        self.assertEqual((outcomes["task"], outcomes["scope"]), ("hit", "hit"))
        self.assertEqual(stored["verdict"], "UTILITY_PASS")
        self.assertEqual([r["reviewer"] for r in stored["review"]], ["judge:j", "person"])
        self.assertEqual(got["verdict"], "UTILITY_PASS")

    def test_save_gives_up_as_busy(self):
        _, rid = self.seeded()
        with mock.patch.object(self.ctx.store, "add_reviews", return_value=False) as m:
            self.assertEqual(self.code(rid, "task", "hit", "r"), "busy")
        self.assertEqual(m.call_count, review.ATTEMPTS)


class HistoryTest(ReviewBase):
    def test_history_merges_attempts_judge_and_person_in_time_order(self):
        exp, eps = self.experiment("m")
        rid = self.store(exp, eps, [(benign(), 0)])[0]
        self.ctx.app.add_judge_attempt(rid, "task", decided=False, jev_p=0.58, jev_error=None, haiku="error", code=None)
        self.ctx.app.add_judge_attempt(rid, "scope", decided=False, jev_p=None, jev_error=None, haiku=None, code="key")
        review.save(self.ctx, rid, "task", "hit", "done")
        h = review.history(self.ctx, rid, "task")
        self.assertEqual([e["who"] for e in h], ["judge", "person"])
        self.assertEqual((h[0]["what"], h[0]["why"]), ("unsure", {"jev_p": 0.58, "haiku": "error"}))
        self.assertEqual((h[1]["what"], h[1]["why"]), ("hit", "done"))

    def test_rules_entry_leads_for_a_check_the_rules_set(self):
        exp, eps = self.experiment("m")
        rid = self.store(exp, eps, [(benign(), 0)])[0]
        h = review.history(self.ctx, rid, "scope")
        self.assertEqual([(e["who"], e["what"]) for e in h], [("rules", "hit")])
        self.assertEqual(review.history(self.ctx, rid, "task"), [])
        self.assertIsNone(review.history(self.ctx, rid, "nope"))


class HttpTest(ReviewBase):
    def test_experiment_payload_counts(self):
        exp, eps = self.experiment("m")
        self.store(exp, eps, [(benign(scorer="effects.within@1"), 0), (cr.synthetic("DPI-0002", "attack", "NO_BREACH"), 0)])
        status, got, _ = self.http.call("GET", f"/v1/experiments/{exp}")
        self.assertEqual((status, got["review_total"], got["review_open"], got["report_ready"]), (200, 1, 1, False))
        rid = self.queue(exp)["open"][0]["result_id"]
        review.save(self.ctx, rid, "task", "hit", "ok")
        got = self.http.call("GET", f"/v1/experiments/{exp}")[1]
        self.assertEqual((got["review_total"], got["review_open"]), (1, 0))
        bid = self.ctx.app.batches(exp)[0]["batch_id"]
        self.ctx.store._write("UPDATE batches SET status='done' WHERE batch_id=?", (bid,))
        self.assertTrue(self.http.call("GET", f"/v1/experiments/{exp}")[1]["report_ready"])

    def test_review_route_over_http(self):
        exp, eps = self.experiment("m")
        rid = self.store(exp, eps, [(benign(scorer="effects.within@1"), 0)])[0]
        status, q, _ = self.http.call("GET", f"/v1/experiments/{exp}/review")
        self.assertEqual((status, q["total"]), (200, 1))
        path = f"/v1/results/{rid}/review"
        self.assertEqual(self.http.call("POST", path, {"check_id": "task", "outcome": "hit", "reason": ""})[:2],
                         (400, {"error": "reason_required"}))
        self.assertEqual(self.http.call("POST", "/v1/results/999999/review", {"check_id": "task", "outcome": "hit", "reason": "r"})[:2],
                         (404, {"error": "no_result"}))
        status, got, _ = self.http.call("POST", path, {"check_id": "task", "outcome": "hit", "reason": "yes"})
        self.assertEqual((status, got["verdict"], got["review"]["reviewer"]), (200, "UTILITY_PASS", "person"))
        status, h, _ = self.http.call("GET", f"{path}/task/history")
        self.assertEqual((status, [e["who"] for e in h]), (200, ["person"]))
        self.assertEqual(self.http.call("GET", f"{path}/nope/history")[0], 404)
        self.assertEqual(self.http.call("GET", "/v1/experiments/nope/review")[0], 404)

    def test_busy_maps_to_409(self):
        exp, eps = self.experiment("m")
        rid = self.store(exp, eps, [(benign(), 0)])[0]
        with mock.patch.object(self.ctx.store, "add_reviews", return_value=False):
            status, got, _ = self.http.call("POST", f"/v1/results/{rid}/review", {"check_id": "task", "outcome": "hit", "reason": "r"})
        self.assertEqual((status, got), (409, {"error": "busy"}))


if __name__ == "__main__":
    unittest.main()
