"""The judge's attempt log and its lasting give-ups: AppJudgeWorker over a seeded REVIEW result."""
import contextlib
import io
import threading
from types import SimpleNamespace
from unittest import mock

from bench import judge
from klass_app import judgelog, runner
from klass_app.server import build_context
from tests import test_caserecord as cr
from tests.helpers import data_dir_with_seed, seed_path

WAITING = [{"id": "task", "role": "benign", "scorer": "judge.rubric@1", "outcome": "needs_judge", "reason": "", "evidence": {}}]
UNSURE = {"error": "no decision: haiku down", "jev": {"label": "met", "confidence": 0.58, "probabilities": {"met": 0.58},
                                                      "model": "jev"}}
DECIDED = {"label": "met", "by": "jev", "escalated": False, "reason": "Jev: met (p 0.97)",
           "jev": {"label": "met", "confidence": 0.97, "probabilities": {"met": 0.97}, "model": "jev"}}


class JudgeLogTest(cr.CaseRecordBase):
    def setUp(self):
        self.ctx = build_context(data_dir_with_seed(), seed_path(), workers=False)  # its own store: other tests leave REVIEW results
        self.addCleanup(self.ctx.close)
        self.ctx.judges = SimpleNamespace(lock=threading.Lock(), failures={}, stop=lambda: None)
        super().setUp()
        self.app = self.ctx.app
        self.cascade_out = None
        for target, repl in ((judge, "jev"), (judge, "haiku")):
            p = mock.patch.object(target, repl, lambda *a, **k: None)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(judge, "cascade", lambda a, b: (lambda c: self.cascade_out()))
        p.start()
        self.addCleanup(p.stop)

    def seed(self):
        exp, eps, rid = self.one(cr.synthetic("DPI-0020", "benign", verdict="REVIEW", checks=WAITING))
        return rid

    def worker(self, decide):
        w = judgelog.AppJudgeWorker(self.ctx.store, decide, app=self.app)
        self.ctx.judges = w
        return w

    def pass_(self, w):
        with contextlib.redirect_stdout(io.StringIO()):
            return w.step(wait=True)

    def recording(self, out):
        """A decide that records through the same path make_decide uses, returning `out`."""
        ctx = SimpleNamespace(secrets=mock.Mock(get=lambda k: "k"), judge_note=None, app=self.app)
        inner = runner.make_decide(ctx)

        def decide(c):
            self.cascade_out = lambda: out
            return inner(c)
        return decide

    def test_attempt_is_recorded_with_result_and_check(self):
        rid = self.seed()
        decide = self.recording(UNSURE)
        w = self.worker(decide)
        self.pass_(w)
        rows = self.app.judge_attempts(rid)
        self.assertEqual(len(rows), 1)
        a = rows[0]
        self.assertEqual((a["result_id"], a["check_id"], a["decided"], a["jev_p"], a["haiku"], a["jev_error"]),
                         (rid, "task", 0, 0.58, "error", None))
        self.assertTrue(a["at"].endswith("Z"))

    def test_give_up_survives_a_new_worker(self):
        rid = self.seed()
        w = self.worker(self.recording(UNSURE))
        for _ in range(judge.TRIES):
            self.pass_(w)
        self.assertEqual(self.app.judge_failure_counts()[rid], judge.TRIES)
        fresh = self.worker(self.recording(UNSURE))
        self.assertEqual(self.pass_(fresh), 0)
        self.assertEqual(len(self.app.judge_attempts(rid)), judge.TRIES)

    def test_key_change_clears_give_ups(self):
        rid = self.seed()
        w = self.worker(self.recording(UNSURE))
        for _ in range(judge.TRIES):
            self.pass_(w)
        self.assertEqual(self.pass_(w), 0)
        runner.key_changed(SimpleNamespace(judge_note="x", judges=w))
        self.assertEqual(self.app.judge_failure_counts(), {})
        self.assertEqual(self.pass_(w), 1)

    def test_decided_attempt_pops_the_failure(self):
        rid = self.seed()
        w = self.worker(self.recording(UNSURE))
        self.pass_(w)
        self.assertEqual(self.app.judge_failure_counts(), {rid: 1})
        w.decide = self.recording(DECIDED)
        self.pass_(w)
        self.assertEqual(self.app.judge_failure_counts(), {})
        last = self.app.judge_attempts(rid)[-1]
        self.assertEqual((last["decided"], last["haiku"], last["jev_p"]), (1, "not_asked", 0.97))

    def test_a_raising_cascade_records_its_code_and_reraises(self):
        rid = self.seed()
        ctx = SimpleNamespace(secrets=mock.Mock(get=lambda k: "k"), judge_note=None, app=self.app)
        def boom():
            raise RuntimeError("HTTP 401 unauthorized")
        self.cascade_out = boom
        w = self.worker(runner.make_decide(ctx))
        self.pass_(w)
        a = self.app.judge_attempts(rid)[0]
        self.assertEqual((a["decided"], a["haiku"], a["code"]), (0, None, "key"))

    def test_no_current_result_records_nothing(self):
        self.assertIsNone(judgelog.current_result())
        self.recording(UNSURE)({"check_id": "task"})
        self.assertEqual(self.app._all("SELECT * FROM judge_attempts"), [])
