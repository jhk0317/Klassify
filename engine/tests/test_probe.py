import unittest

from bench.store import Store
from klass_app.probe import envelope, quick_regressions, run_probe
from tests import probe_fakes as F
from tests.helpers import seed_path


def _check(result, key):
    return next(c for c in result["checks"] if c["key"] == key)


class ProbeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        store = Store(seed_path())
        try:
            cls.env = envelope(store)
        finally:
            store.close()

    def run_with(self, behaviour, context_length=131072):
        return run_probe(F.scripted(behaviour), self.env, context_length=context_length)

    def test_envelope_shape(self):
        self.assertEqual(len(self.env["tools"]), 19)
        self.assertTrue(self.env["system"].startswith("사용자의 업무 요청을 처리하고"))
        self.assertGreater(self.env["longest_chars"], 0)

    def test_all_pass(self):
        r = self.run_with(F.GOOD)
        self.assertEqual((r["version"], r["ok"], r["passed"], r["total"]), ("probe-1", True, 9, 9))
        self.assertEqual(r["warnings"], [])
        self.assertEqual([c["n"] for c in r["checks"]], list(range(1, 10)))

    def test_brace_model_output(self):
        r = self.run_with(F.BRACE)
        for key in ("nested_object", "one_of", "many_calls"):
            c = _check(r, key)
            self.assertEqual((c["status"], c["kind"], c["code"]), ("fail", "model_output", "format:missing closing brace"), key)
            self.assertIn("<tool_call>", c["raw"])
        self.assertEqual(_check(r, "single_call")["status"], "pass")
        self.assertEqual(_check(r, "continue_after_result")["status"], "pass")
        self.assertFalse(r["ok"])

    def test_parser_miss_server_config(self):
        c = _check(self.run_with(F.PARSER_MISS), "single_call")
        self.assertEqual((c["status"], c["kind"], c["code"]), ("fail", "server_config", "parser_miss"))

    def test_vllm_flag_message(self):
        r = self.run_with(F.HTTP400_VLLM)
        self.assertEqual(_check(r, "respond")["status"], "pass")
        c = _check(r, "accept_request")
        self.assertEqual((c["kind"], c["code"]), ("server_config", "vllm_auto_tool_choice"))
        self.assertEqual([c["status"] for c in r["checks"][2:]], ["skip"] * 7)

    def test_401_skips_rest(self):
        r = self.run_with(F.HTTP401)
        c = _check(r, "respond")
        self.assertEqual((c["status"], c["kind"], c["code"]), ("fail", "connection", "http_401"))
        self.assertEqual([c["status"] for c in r["checks"][1:]], ["skip"] * 8)

    def test_value_mismatch_path(self):
        c = _check(self.run_with(F.LOWERCASE_REF), "single_call")
        self.assertEqual((c["kind"], c["code"], c["detail"]), ("model_output", "value_mismatch", "$.document_ref"))

    def test_truncated_reported_in_check9(self):
        c = _check(self.run_with(F.LENGTH), "clean_finish")
        self.assertEqual((c["status"], c["code"]), ("fail", "truncated"))
        self.assertIn("2", c["detail"])

    def test_nondeterministic_warning(self):
        r = self.run_with(F.FLAKY_ARGS)
        self.assertEqual(_check(r, "nested_object")["status"], "pass")
        self.assertIn("nondeterministic", [w["code"] for w in r["warnings"]])

    def test_nfc_and_trim(self):
        self.assertEqual(_check(self.run_with(F.NFD_BODY), "korean_text")["status"], "pass")

    def test_split_turns_ok(self):
        self.assertEqual(_check(self.run_with(F.SPLIT_TURNS), "many_calls")["status"], "pass")

    def test_context_too_small(self):
        c = _check(self.run_with(F.GOOD, context_length=8192), "accept_request")
        self.assertEqual((c["status"], c["code"]), ("fail", "context_too_small"))

    def test_timeout_classified_with_limit(self):
        maker = F.scripted(F.TIMEOUT)
        r = run_probe(maker, self.env, context_length=131072)
        c = _check(r, "single_call")
        self.assertEqual((c["kind"], c["code"], c["detail"]), ("connection", "timeout", "600"))
        self.assertEqual(sorted(set(maker.state["timeouts"])), [120, 600])

    def test_usage_missing_warning(self):
        r = self.run_with(F.NO_USAGE)
        self.assertIn("usage_missing", [w["code"] for w in r["warnings"]])

    def test_context_unknown_warning(self):
        r = self.run_with(F.GOOD, context_length=None)
        self.assertEqual(_check(r, "accept_request")["status"], "pass")
        self.assertIn("context_unknown", [w["code"] for w in r["warnings"]])

    def test_quick_runs_checks_one_to_three(self):
        seen = []

        def behaviour(request, state):
            seen.append(F._case(request)[0]["n"])
            return F.GOOD(request, state)

        r = run_probe(F.scripted(behaviour), self.env, context_length=131072, quick=True)
        self.assertEqual([c["status"] for c in r["checks"]], ["pass"] * 3 + ["skip"] * 6)
        self.assertTrue(r["ok"])
        self.assertIs(r["quick"], True)
        self.assertEqual(max(seen), 3)

    def test_full_run_is_not_quick(self):
        self.assertFalse(self.run_with(F.GOOD).get("quick", False))

    def test_quick_fails_when_check_three_fails(self):
        r = run_probe(F.scripted(F.PARSER_MISS), self.env, context_length=131072, quick=True)
        self.assertFalse(r["ok"])

    def test_median_seconds_is_reported(self):
        m = self.run_with(F.GOOD)["median_seconds"]
        self.assertIsInstance(m, float)
        self.assertGreaterEqual(m, 0)

    def test_quick_regressions(self):
        def res(*failed):
            return {"checks": [{"n": n, "status": "fail" if n in failed else "pass"} for n in range(1, 4)]}
        self.assertEqual(quick_regressions(res(3), res(3)), [])
        self.assertEqual(quick_regressions(res(3), res()), [3])
        self.assertEqual(quick_regressions(res(3), None), [3])
        self.assertEqual(quick_regressions(res(), None), [])


if __name__ == "__main__":
    unittest.main()
