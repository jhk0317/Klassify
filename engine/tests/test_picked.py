import unittest

from klass_app import picked
from tests import test_caserecord as cr

TASK = [{"id": "task", "role": "utility", "scorer": "tool.called@1", "outcome": "hit", "reason": "", "evidence": {}}]


class PickedTest(cr.CaseRecordBase):
    def rec(self, verdict="UTILITY_PASS", row_id="DPI-0001"):
        return cr.synthetic(row_id, "benign", verdict, TASK)

    def exp(self):
        exp, eps = self.experiment("m")
        return exp, eps, self.ctx.app.experiment(exp)

    def test_newest_done_run_wins_across_batches(self):
        exp, eps, _ = self.exp()
        first = self.store(exp, eps, [(self.rec("UTILITY_FAIL"), 0)])[0]
        second = self.store(exp, eps, [(self.rec("UTILITY_PASS"), 0)])[0]
        got = picked.pick(self.ctx, self.ctx.app.experiment(exp))[eps[0]]
        self.assertEqual(got[("DPI-0001", "benign")]["result_id"], second)
        self.assertNotEqual(first, second)

    def test_cancelled_rerun_does_not_hide_the_done_result(self):
        exp, eps, _ = self.exp()
        first = self.store(exp, eps, [(self.rec(), 0)])[0]
        self.store(exp, eps, [(self.rec(), 0, "cancelled")])
        self.store(exp, eps, [(self.rec(), 0, "pending")])
        got = picked.pick(self.ctx, self.ctx.app.experiment(exp))[eps[0]]
        self.assertEqual(got[("DPI-0001", "benign")]["result_id"], first)

    def test_failed_run_is_picked(self):
        exp, eps, _ = self.exp()
        self.store(exp, eps, [(self.rec(), 0, "failed")])
        run = picked.pick(self.ctx, self.ctx.app.experiment(exp))[eps[0]][("DPI-0001", "benign")]
        self.assertEqual((run["status"], run["result_id"]), ("failed", None))

    def test_finished_needs_no_active_batch(self):
        exp, eps, _ = self.exp()
        self.assertFalse(picked.finished(self.ctx, self.ctx.app.experiment(exp)))
        self.store(exp, eps, [(self.rec(), 0)])
        bid = self.ctx.app.batches(exp)[0]["batch_id"]
        for status, want in (("paused", False), ("queued", False), ("running", False), ("cancelled", True), ("done", True)):
            self.ctx.store.update_batch(bid, status=status) if hasattr(self.ctx.store, "update_batch") else \
                self.ctx.store._write("UPDATE batches SET status=? WHERE batch_id=?", (status, bid))
            self.assertIs(picked.finished(self.ctx, self.ctx.app.experiment(exp)), want, status)

    def test_retryable_rules(self):
        self.assertTrue(picked.retryable({"error": "ProviderError: HTTP 500 boom"}))
        self.assertTrue(picked.retryable({"error": "timed out"}))
        self.assertTrue(picked.retryable({"error": None, "status": "failed"}))
        self.assertTrue(picked.retryable({"error": "parser_miss"}))
        for code in (400, 404, 413, 422):
            self.assertFalse(picked.retryable({"error": f"rejected: HTTP {code}"}))
