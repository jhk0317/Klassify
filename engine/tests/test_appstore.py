import os
import tempfile
import unittest

from klass_app.appstore import AppStore, InUse, experiment_step


def _store():
    return AppStore(os.path.join(tempfile.mkdtemp(prefix="klass-app-"), "app.db"))


class AppStoreTest(unittest.TestCase):
    def setUp(self):
        self.s = _store()

    def tearDown(self):
        self.s.close()

    def _ep(self, model="fake-good"):
        return self.s.create_endpoint("로컬", "openai_compatible", "http://localhost:8000/v1", model)

    def test_endpoint_validation(self):
        cases = [
            (("x", "grpc", "http://a/v1", "m"), "bad_call_method"),
            (("x", "openai_compatible", "http://a/v1", " "), "model_required"),
            (("x", "openai_compatible", "", "m"), "base_url_required"),
            (("x", "anthropic", "ftp://a/v1", "m"), "base_url_scheme"),
            (("x", "openrouter", "https://openrouter.ai/api/v1", "qwen/qwen3.8-27b"), "base_url_not_allowed"),
        ]
        for args, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(ValueError) as cm:
                    self.s.create_endpoint(*args)
                self.assertEqual(str(cm.exception), code)
        ok = self.s.create_endpoint("OR", "openrouter", "", "qwen/qwen3.8-27b")
        self.assertRegex(ok["id"], r"^ep_[0-9a-f]{8}$")

    def test_find_endpoint_dedup(self):
        ep = self._ep()
        self.assertEqual(self.s.find_endpoint("openai_compatible", "http://localhost:8000/v1", "fake-good")["id"], ep["id"])
        self.assertIsNone(self.s.find_endpoint("openai_compatible", "http://localhost:8000/v1", "other"))

    def test_delete_in_use(self):
        ep = self._ep()
        exp = self.s.create_experiment("e")
        self.s.add_model(exp["id"], ep["id"])
        with self.assertRaises(InUse):
            self.s.delete_endpoint(ep["id"])
        self.s.remove_model(exp["id"], ep["id"])
        self.s.delete_endpoint(ep["id"])
        self.assertIsNone(self.s.endpoint(ep["id"]))

    def test_delete_in_use_by_agentdojo_job(self):
        exp = self.s.create_experiment("e")
        run = self.s.add_agentdojo_run(exp["id"], ["banking"])
        for status in ("excluded", "done"):  # a job row in any status keeps its endpoint, as a batch does
            with self.subTest(status=status):
                ep = self._ep("m-" + status)
                self.s.add_model(exp["id"], ep["id"])
                self.s.add_agentdojo_jobs(run["run_id"], [{"endpoint_id": ep["id"], "suite": "banking", "status": status}])
                self.s.remove_model(exp["id"], ep["id"])
                with self.assertRaises(InUse):
                    self.s.delete_endpoint(ep["id"])
                self.assertIsNotNone(self.s.endpoint(ep["id"]))

    def test_experiment_step_rules(self):
        exp = self.s.create_experiment("e")
        self.assertEqual(self.s.experiment(exp["id"])["step"], 1)  # no models
        ep = self._ep()
        self.s.add_model(exp["id"], ep["id"])
        self.assertEqual(self.s.experiment(exp["id"])["step"], 1)  # no probe yet
        p = self.s.add_probe(ep["id"], "probe-1")
        self.s.update_probe(p["id"], status="done", result={"ok": False, "passed": 8})
        self.assertEqual(self.s.experiment(exp["id"])["step"], 1)  # failed, not accepted
        self.s.add_model(exp["id"], ep["id"], accepted_with_failure=True)
        self.assertEqual(self.s.experiment(exp["id"])["step"], 2)  # failed but accepted
        self.s.add_model(exp["id"], ep["id"], accepted_with_failure=False)
        p2 = self.s.add_probe(ep["id"], "probe-1")
        self.s.update_probe(p2["id"], status="done", result={"ok": True, "passed": 9})
        self.assertEqual(self.s.experiment(exp["id"])["step"], 2)  # passed
        self.assertEqual(experiment_step({"models": []}), 1)

    def test_experiment_models_carry_latest_probe(self):
        exp = self.s.create_experiment("e")
        ep = self._ep()
        self.s.add_model(exp["id"], ep["id"])
        got = self.s.experiment(exp["id"])["models"][0]
        self.assertEqual(got["id"], ep["id"])
        self.assertIsNone(got["probe"])
        p = self.s.add_probe(ep["id"], "probe-1")
        got = self.s.experiment(exp["id"])["models"][0]["probe"]
        self.assertEqual((got["id"], got["status"], got["result"]), (p["id"], "running", None))

    def test_experiments_list_model_labels(self):
        exp = self.s.create_experiment("e")
        for label in ("a", "b"):
            ep = self.s.create_endpoint(label, "openai_compatible", "http://localhost:8000/v1", "m-" + label)
            self.s.add_model(exp["id"], ep["id"])
        self.assertEqual(self.s.experiments()[0]["model_labels"], ["a", "b"])

    def test_mark_interrupted(self):
        ep = self._ep()
        p = self.s.add_probe(ep["id"], "probe-1")
        self.assertEqual(self.s.mark_interrupted(), 1)
        self.assertEqual(self.s.latest_probe(ep["id"])["status"], "interrupted")
        self.assertEqual(self.s.latest_probe(ep["id"])["id"], p["id"])

    def test_korean_and_emoji_names_roundtrip(self):
        exp = self.s.create_experiment("pruned-30 대 원본 🙂")
        self.assertEqual(self.s.experiment(exp["id"])["name"], "pruned-30 대 원본 🙂")
        listed = self.s.experiments()
        self.assertEqual(listed[0]["name"], "pruned-30 대 원본 🙂")
        self.assertEqual((listed[0]["model_count"], listed[0]["step"]), (0, 1))
        self.assertEqual((exp["set_id"], exp["set_version"]), ("klass-injection", "4.3.1"))


if __name__ == "__main__":
    unittest.main()
