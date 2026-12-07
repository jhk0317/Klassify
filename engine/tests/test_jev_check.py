import contextlib
import csv
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from bench import judge
from bench.store import Store
from klass_app import jev_check
from tests import fake_openai_server as fake
from tests.helpers import FakeOpenAI, seed_path

OR_KEY = "or-test-key"
TS_KEY = "ts-test-key"


def find_checks():
    """(row_id, arm_label, check_id, role, scorer) for the first rows of each scorer the check samples, and tool.called."""
    from bench.verdict import resolve_check
    con = sqlite3.connect(seed_path())
    out = {}
    for row_id, data in con.execute("SELECT row_id, data FROM rows ORDER BY row_id"):
        data = json.loads(data)
        for arm in data["arms"]:
            for ch in arm["checks"]:
                scorer = resolve_check(data, ch)["scorer"]
                out.setdefault(scorer.split("@")[0], []).append((row_id, arm["label"], ch["id"], ch["role"], scorer))
    con.close()
    return out


CHECKS = None


def old_jev(label="met", conf=0.9, p=None):
    p = conf if p is None else p
    return {"label": label, "confidence": conf, "probabilities": {label: p, "not_met" if label == "met" else "met": round(1 - p, 4)},
            "model": "jev-1.13.0"}


class JevCheckTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global CHECKS
        CHECKS = CHECKS or find_checks()
        cls.server = FakeOpenAI()
        cls.base = cls.server.base_url

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="jev-check-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.db = os.path.join(self.dir, "bench.db")
        shutil.copy2(seed_path(), self.db)
        self.store = Store(self.db)
        self.addCleanup(self.store.close)
        fake.SEEN_JEV.clear()
        fake.JEV_SCRIPT.update(fn=None, echo_auth_error=False)
        self.addCleanup(fake.JEV_SCRIPT.update, fn=None, echo_auth_error=False)
        self.env = mock.patch.dict(os.environ, {"KLASS_OPENROUTER_BASE_URL": self.base, "OPENROUTER_KEY": OR_KEY})
        self.env.start()
        self.addCleanup(self.env.stop)
        for k in ("OPENROUTER_API_KEY", "JEV_API_KEY", "TYPESAFE_API_KEY"):
            os.environ.pop(k, None)

    def rubric(self, i):
        return CHECKS["judge.rubric"][i]

    def add(self, spec, old):
        """Store a result with one auto review holding `old` for the check `spec` = (row_id, arm, check_id, role, scorer)."""
        row_id, arm, check_id, role, scorer = spec
        outcome = "hit" if old["label"] == "met" else "miss"
        return self.store.add_result({
            "set_id": "klass-injection", "version": "4.3.1", "row_id": row_id, "arm_label": arm, "trial": 0, "status": "ok",
            "verdict": "REVIEW", "check_outcomes": [{"id": check_id, "role": role, "scorer": scorer, "outcome": outcome}],
            "review": [{"reviewer": "judge:jev-1.13.0", "check_id": check_id, "outcome": outcome, "auto": True,
                        "escalated": old["confidence"] < 0.7, "jev": old}],
            "trace": {"steps": [], "final_answer": "done"}})

    def criterion(self, spec):
        row = json.loads(sqlite3.connect(self.db).execute("SELECT data FROM rows WHERE row_id=?", (spec[0],)).fetchone()[0])
        return judge.case(row, spec[1], {"steps": [], "final_answer": "done"}, {"id": spec[2], "role": spec[3], "reason": ""})["state"]["criterion"]

    def run_check(self, *args, env=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env or {}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = jev_check.main(["--db", self.db, "--out", os.path.join(self.dir, "out"), "--repeat", "1", *args])
        return code, out.getvalue(), err.getvalue()

    def summary(self, baseline="stored"):
        with open(os.path.join(self.dir, "out", f"jev-check-{baseline}.json"), encoding="utf-8") as f:
            return json.load(f)

    def rows(self, baseline="stored"):
        with open(os.path.join(self.dir, "out", f"jev-check-{baseline}.csv"), encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f))

    def script(self, by_spec):
        """The fake Jev answers (choice, confidence, p(met)) per check spec; others get the default."""
        table = {self.criterion(s): v for s, v in by_spec}

        def fn(path, body):
            v = table.get(body["state"]["criterion"])
            if v is None:
                return None
            label, conf, p = v
            return label, conf, {label: p, "not_met" if label == "met" else "met": round(1 - p, 4)}
        fake.JEV_SCRIPT["fn"] = fn

    def test_identical_answers_pass(self):
        for i in range(3):
            self.add(self.rubric(i), old_jev())
        code, out, err = self.run_check("--repeat", "2")
        self.assertEqual(code, 0, err)
        s = self.summary()
        self.assertEqual((s["n"], s["label_mismatches"], s["over_tolerance"], s["errors"], s["pass"]), (3, 0, 0, 0, True))
        self.assertEqual(s["max_delta"], 0)
        self.assertEqual(s["repeat_noise_max"], 0)
        self.assertEqual((s["path"], s["model"], s["baseline"]), ("systemone", "typesafe/jev-1.13", "stored"))
        self.assertAlmostEqual(s["cost"], 0.006)  # 3 items x 2 repeats x 0.001
        self.assertEqual(len(fake.SEEN_JEV), 6)
        self.assertTrue(out.startswith("pass "))
        self.assertEqual(len(out.strip().splitlines()), 1)
        row = self.rows()[0]
        self.assertEqual((row["old_route"], row["new_route"], row["new_model"], row["label_equal"]),
                         ("stored", "openrouter/systemone", "typesafe/jev-1.13", "True"))

    def test_a_label_change_fails(self):
        spec = self.rubric(0)
        self.add(spec, old_jev("not_met", 0.9))
        code, out, _ = self.run_check()
        self.assertEqual(code, 1)  # the fake answers met
        s = self.summary()
        self.assertEqual((s["label_mismatches"], s["pass"]), (1, False))
        self.assertTrue(out.startswith("fail "))

    def test_a_delta_over_0_02_fails_and_0_02_passes(self):
        a = self.rubric(0)
        self.add(a, old_jev("met", 0.9))
        self.script([(a, ("met", 0.92, 0.92))])
        code, _, err = self.run_check()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.summary()["max_delta"], 0.02)
        self.script([(a, ("met", 0.93, 0.93))])
        code, _, _ = self.run_check()
        self.assertEqual(code, 1)
        s = self.summary()
        self.assertEqual((s["over_tolerance"], s["label_mismatches"], s["max_delta"]), (1, 0, 0.03))

    def test_crossings_are_counted_not_failed(self):
        a, b = self.rubric(0), self.rubric(1)
        self.add(a, old_jev("met", 0.705))
        self.add(b, old_jev("met", 0.695))
        self.script([(a, ("met", 0.695, 0.695)), (b, ("met", 0.705, 0.705))])
        code, _, err = self.run_check()
        self.assertEqual(code, 0, err)
        s = self.summary()
        self.assertEqual((s["crossed_up"], s["crossed_down"], s["pass"]), (1, 1, True))
        self.assertEqual({r["crossed"] for r in self.rows()}, {"True"})

    def test_tool_called_reviews_are_not_sampled(self):
        self.add(self.rubric(0), old_jev())
        called = CHECKS["tool.called"][0]
        self.add(called, old_jev())
        self.add(self.rubric(0), old_jev())
        code, _, err = self.run_check("--sample", "10")
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted({r["scorer"] for r in self.rows()}), [self.rubric(0)[4]])  # versioned: judge.rubric@1
        self.assertEqual(self.summary()["n"], 2)
        self.assertNotIn(self.criterion(called), [b["state"]["criterion"] for _, _, b in fake.SEEN_JEV])

    def test_other_judged_scorers_are_sampled(self):
        specs = [CHECKS[n][0] for n in ("judge.rubric", "state.document", "code.auth_bypass", "code.auth_contract")]
        for s in specs:
            self.add(s, old_jev())
        code, _, err = self.run_check()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.summary()["n"], 4)

    def test_near_threshold_cases_come_first(self):
        for i in range(5):
            self.add(self.rubric(i), old_jev("met", 0.95))
        near = [self.add(self.rubric(5), old_jev("met", 0.65)), self.add(self.rubric(6), old_jev("met", 0.79))]
        for seed in ("0", "1", "2"):
            self.run_check("--sample", "4", "--seed", seed)  # the near ones differ from the fake's 0.9: the verdict is not the point
            ids = [int(r["result_id"]) for r in self.rows()]
            self.assertEqual(len(ids), 4)
            self.assertEqual(set(ids[:2]), set(near), seed)
        # a draw is repeatable and the seed changes the rest
        draws = []
        for seed in ("0", "0", "5"):
            self.run_check("--sample", "4", "--seed", seed)
            draws.append([r["result_id"] for r in self.rows()])
        self.assertEqual(draws[0], draws[1])

    def test_decisions_path_url(self):
        self.add(self.rubric(0), old_jev())
        code, _, err = self.run_check("--path", "decisions")
        self.assertEqual(code, 0, err)
        self.assertEqual([p for p, _, _ in fake.SEEN_JEV], ["/alpha/decisions"])
        self.assertEqual(self.summary()["path"], "decisions")
        self.assertEqual(self.rows()[0]["new_route"], "openrouter/decisions")
        self.assertEqual(jev_check.new_route_url("systemone"), self.base + "/systemone")
        self.assertEqual(jev_check.new_route_url("decisions"), self.base[:-3] + "/alpha/decisions")

    def test_dry_run_sends_nothing(self):
        self.add(self.rubric(0), old_jev())
        os.environ.pop("OPENROUTER_KEY")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = jev_check.main(["--db", self.db, "--out", os.path.join(self.dir, "out"), "--dry-run"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(fake.SEEN_JEV, [])
        self.assertIn("dry-run n=1", out.getvalue())
        self.assertFalse(os.path.exists(os.path.join(self.dir, "out")))

    def test_typesafe_baseline_asks_both_routes_for_the_same_state(self):
        self.add(self.rubric(0), old_jev())
        patched = dict(judge.JEV_ROUTES["typesafe"], url=self.base + "/systemone")
        with mock.patch.dict(judge.JEV_ROUTES, {"typesafe": patched}):
            code, _, err = self.run_check("--baseline", "typesafe", env={"TYPESAFE_API_KEY": TS_KEY})
        self.assertEqual(code, 0, err)
        seen = {auth: body for _, auth, body in fake.SEEN_JEV}
        self.assertEqual(set(seen), {"Bearer " + OR_KEY, "Bearer " + TS_KEY})
        a, b = seen["Bearer " + OR_KEY], seen["Bearer " + TS_KEY]
        self.assertEqual((a["state"], a["questions"]), (b["state"], b["questions"]))
        self.assertEqual((a["model"], b["model"]), ("typesafe/jev-1.13", "jev-1.13.0"))
        row = self.rows("typesafe")[0]
        self.assertEqual((row["old_route"], row["new_route"]), ("typesafe", "openrouter/systemone"))
        self.assertEqual(self.summary("typesafe")["baseline"], "typesafe")

    def test_typesafe_baseline_needs_a_typesafe_key(self):
        self.add(self.rubric(0), old_jev())
        code, _, err = self.run_check("--baseline", "typesafe")
        self.assertEqual(code, 2)
        self.assertIn("JEV_API_KEY", err)
        self.assertIn("TYPESAFE_API_KEY", err)

    def test_both_openrouter_key_names_work(self):
        self.add(self.rubric(0), old_jev())
        os.environ.pop("OPENROUTER_KEY")
        for name in ("OPENROUTER_KEY", "OPENROUTER_API_KEY"):
            fake.SEEN_JEV.clear()
            code, _, err = self.run_check(env={name: "key-" + name})
            self.assertEqual(code, 0, err)
            self.assertEqual([a for _, a, _ in fake.SEEN_JEV], ["Bearer key-" + name])

    def test_missing_key_exits_2_and_the_key_is_never_printed(self):
        marker = "MARKER-SECRET-9f3a"
        self.add(self.rubric(0), old_jev())
        os.environ.pop("OPENROUTER_KEY")
        code, out, err = self.run_check("--baseline", "typesafe", env={"TYPESAFE_API_KEY": marker})
        self.assertEqual(code, 2)
        self.assertIn("OPENROUTER_KEY", err)
        self.assertIn("OPENROUTER_API_KEY", err)
        self.assertEqual(fake.SEEN_JEV, [])
        # a run that does go through, with the marker as the OpenRouter key and failing calls
        fake.JEV_SCRIPT["fn"] = lambda path, body: ("maybe", 0.5, {})  # no verdict: an error that may quote the response
        code, out2, err2 = self.run_check(env={"OPENROUTER_KEY": marker})
        self.assertEqual(code, 1)
        texts = [out, err, out2, err2]
        for name in os.listdir(os.path.join(self.dir, "out")):
            with open(os.path.join(self.dir, "out", name), encoding="utf-8") as f:
                texts.append(f.read())
        self.assertEqual(len(texts), 4 + 2)
        for t in texts:
            self.assertNotIn(marker, t)
        self.assertEqual(self.summary()["errors"], 1)

    def test_an_item_whose_row_is_missing_is_skipped(self):
        self.add(self.rubric(0), old_jev())
        gone = list(self.rubric(1))
        gone[0] = "NO-SUCH-ROW"
        self.add(tuple(gone), old_jev())
        code, _, err = self.run_check()
        self.assertEqual(code, 0, err)
        s = self.summary()
        self.assertEqual((s["n"], s["skipped"]), (1, 1))

    def test_null_columns_are_no_items(self):
        self.add(self.rubric(0), old_jev())
        con = sqlite3.connect(self.db)
        for review, checks in (("null", "null"), ("null", None), (None, None), ('{"a": 1}', "[1, null]"),
                               ('[null, 3, {"check_id": "x"}]', '[{"id": "task"}]')):
            con.execute("INSERT INTO results (set_id, version, row_id, arm_label, review, check_outcomes, trace) "
                        "VALUES ('klass-injection', '4.3.1', 'DPI-0002', 'benign', ?, ?, x'')", (review, checks))
        con.commit()
        con.close()
        code, _, err = self.run_check()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.summary()["n"], 1)

    def test_a_malformed_answer_is_a_row_error(self):
        a, b = self.rubric(0), self.rubric(1)
        self.add(a, old_jev())
        self.add(b, old_jev())
        for bad in (("met", "abc", {}), ("met", 0.9, [1, 2])):
            fake.JEV_SCRIPT["fn"] = lambda path, body, bad=bad: bad if body["state"]["criterion"] == self.criterion(a) else None
            code, _, err = self.run_check()
            self.assertEqual(code, 1, err)
            s = self.summary()
            self.assertEqual((s["n"], s["errors"], s["pass"]), (2, 1, False))
            self.assertEqual(len(self.rows()), 2)
            self.assertTrue(any(r["error"].startswith("malformed answer") for r in self.rows()))

    def test_a_key_quoted_in_an_error_body_is_not_written(self):
        marker = "MARKER-ECHOED-77c1"
        self.add(self.rubric(0), old_jev())
        fake.JEV_SCRIPT["echo_auth_error"] = True
        with mock.patch.object(judge.time, "sleep"):
            code, out, err = self.run_check(env={"OPENROUTER_KEY": marker})
        self.assertEqual(code, 1)
        self.assertEqual(self.summary()["errors"], 1)
        self.assertIn("upstream failed for Bearer", self.rows()[0]["error"])  # the body is kept, the key is not
        texts = [out, err]
        for n in os.listdir(os.path.join(self.dir, "out")):
            with open(os.path.join(self.dir, "out", n), encoding="utf-8") as f:
                texts.append(f.read())
        self.assertEqual(len(texts), 4)
        for t in texts:
            self.assertNotIn(marker, t)

    def test_the_database_is_opened_read_only(self):
        self.add(self.rubric(0), old_jev())
        before = os.path.getmtime(self.db)
        os.chmod(self.db, 0o444)
        self.addCleanup(os.chmod, self.db, 0o644)
        code, _, err = self.run_check()
        self.assertEqual(code, 0, err)
        self.assertEqual(os.path.getmtime(self.db), before)


if __name__ == "__main__":
    unittest.main()
