import os
import sqlite3
import tempfile
import unittest

from klass_app.appstore import AppStore, InUse, SERVING_LIVE, SERVING_STATUSES, SCHEMA, LAMBDA_SCHEME, config_key, experiment_step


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


LAMBDA_CONFIG = {
    "repo": "Qwen/Qwen2.5-1.5B-Instruct", "revision": "a" * 40, "vllm_version": "0.34.0",
    "image_digest": "sha256:" + "6" * 64, "dtype": "bfloat16", "max_model_len": 8192, "max_model_len_reduced": 0,
    "gpu_memory_utilization": 0.9, "tool_call_parser": "hermes", "parser_auto": True, "reasoning_parser": None,
    "generation_config": {"temperature": 0.7}, "quantization": None, "weights_bytes": 3_000_000_000,
    "download_bytes": 3_100_000_000, "tensor_heads": 12, "kv_bytes_per_token": 28_672, "kv_heads": 2, "max_context": 32768,
    "token_needed": False,
}


class LambdaStoreTest(unittest.TestCase):
    def setUp(self):
        self.s = _store()

    def tearDown(self):
        self.s.close()

    def test_lambda_endpoint_dedupes_by_config(self):
        a = self.s.add_lambda_endpoint(dict(LAMBDA_CONFIG))
        b = self.s.add_lambda_endpoint(dict(LAMBDA_CONFIG))
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(len(self.s.endpoints()), 1)
        c = self.s.add_lambda_endpoint(dict(LAMBDA_CONFIG, tool_call_parser="llama3_json"))
        d = self.s.add_lambda_endpoint(dict(LAMBDA_CONFIG, max_model_len=4096))
        self.assertEqual(len({a["id"], c["id"], d["id"]}), 3)
        # a field outside the key does not change identity
        self.assertEqual(config_key(LAMBDA_CONFIG), config_key(dict(LAMBDA_CONFIG, weights_bytes=1)))

    def test_lambda_endpoint_shape(self):
        ep = self.s.add_lambda_endpoint(dict(LAMBDA_CONFIG))
        self.assertTrue(ep["base_url"].startswith(LAMBDA_SCHEME))
        self.assertEqual(ep["base_url"], LAMBDA_SCHEME + config_key(LAMBDA_CONFIG))
        self.assertEqual(ep["label"], "Qwen/Qwen2.5-1.5B-Instruct (Lambda)")
        self.assertEqual(ep["call_method"], "openai_compatible")
        self.assertEqual(ep["model"], "Qwen/Qwen2.5-1.5B-Instruct")
        self.assertEqual(ep["lambda"], LAMBDA_CONFIG)
        self.assertEqual(self.s.lambda_endpoint(ep["id"]), LAMBDA_CONFIG)
        self.assertIsNone(self.s.lambda_endpoint("ep_nope"))
        self.assertEqual(len(config_key(LAMBDA_CONFIG)), 12)

    def test_user_route_cannot_make_lambda_url(self):
        with self.assertRaises(ValueError) as cm:
            self.s.create_endpoint("x", "openai_compatible", "lambda://abc", "m")
        self.assertEqual(str(cm.exception), "base_url_scheme")

    def test_existing_database_gains_the_tables(self):
        path = os.path.join(tempfile.mkdtemp(prefix="klass-app-"), "app.db")
        old = sqlite3.connect(path)
        old.executescript(SCHEMA.split("CREATE TABLE IF NOT EXISTS lambda_endpoints")[0])
        old.execute("INSERT INTO endpoints VALUES ('ep_00000001', 'x', 'openai_compatible', 'http://a/v1', 'm', 'now')")
        old.commit()
        old.close()
        s = AppStore(path)
        try:
            self.assertEqual(s.lambda_settings()["idle_minutes"], 20)
            self.assertEqual(s.servings(), [])
            self.assertEqual(len(s.endpoints()), 1)
        finally:
            s.close()

    def test_endpoint_table_without_kv_heads_gains_the_column(self):
        path = os.path.join(tempfile.mkdtemp(prefix="klass-app-"), "app.db")
        old = sqlite3.connect(path)
        before = SCHEMA.replace(" kv_heads INTEGER,", "")
        self.assertNotEqual(before, SCHEMA)  # the schema names the column
        old.executescript(before)
        self.assertNotIn("kv_heads", {r[1] for r in old.execute("PRAGMA table_info(lambda_endpoints)")})
        old.commit()
        old.close()
        s = AppStore(path)
        try:
            self.assertIn("kv_heads", {r[1] for r in s.db.execute("PRAGMA table_info(lambda_endpoints)")})
            self.assertIsNone(s.add_lambda_endpoint({k: v for k, v in LAMBDA_CONFIG.items() if k != "kv_heads"})["lambda"]["kv_heads"])
            self.assertEqual(s.add_lambda_endpoint(dict(LAMBDA_CONFIG, tool_call_parser="x"))["lambda"]["kv_heads"], 2)
        finally:
            s.close()

    def test_settings_defaults_and_validation(self):
        self.assertEqual(self.s.lambda_settings(),
                         {"idle_minutes": 20, "quit_with_runs": "keep", "watchdog": True, "watchdog_hours": 12})
        for patch in ({"idle_minutes": 15}, {"quit_with_runs": "x"}, {"watchdog": "yes"}, {"watchdog_hours": 7}, {"nope": 1}):
            with self.subTest(patch=patch):
                with self.assertRaises(ValueError) as cm:
                    self.s.set_lambda_settings(patch)
                self.assertEqual(str(cm.exception), "bad_setting")
        self.assertEqual(self.s.lambda_settings()["idle_minutes"], 20)
        out = self.s.set_lambda_settings({"idle_minutes": None, "watchdog_hours": None, "quit_with_runs": "terminate",
                                          "watchdog": False})
        self.assertEqual(out, {"idle_minutes": None, "quit_with_runs": "terminate", "watchdog": False, "watchdog_hours": None})
        self.assertEqual(self.s.lambda_settings(), out)
        self.assertEqual(self.s.set_lambda_settings({"idle_minutes": 60})["idle_minutes"], 60)

    def _serving(self, ep, **kw):
        fields = dict(purpose="batch", instance_type="gpu_1x_a10", region="us-west-1", price_cents_per_hour=75)
        fields.update(kw)
        return self.s.add_serving(ep["id"], **fields)

    def test_servings_live_filter(self):
        ep = self.s.add_lambda_endpoint(dict(LAMBDA_CONFIG))
        a = self._serving(ep)
        b = self._serving(ep, status="ready")
        c = self._serving(ep)
        self.assertRegex(a["id"], r"^sv_[0-9a-f]{8}$")
        self.assertEqual(a["status"], "launching")
        self.assertEqual([x["status"] for x in a["steps"]], ["wait"] * 7)
        self.s.update_serving(c["id"], status="ended", end_reason="idle", terminate_pending=False)
        self.assertEqual({x["id"] for x in self.s.servings(live=True)}, {a["id"], b["id"]})
        self.assertEqual([x["id"] for x in self.s.servings(live=False)], [c["id"]])
        self.assertEqual(len(self.s.servings(endpoint_id=ep["id"])), 3)
        self.assertEqual(self.s.servings(endpoint_id="ep_nope"), [])
        self.s.update_serving(a["id"], step=3, steps=[{"n": 1, "status": "done", "seconds": 2, "detail": None}])
        self.assertEqual(self.s.serving(a["id"])["step"], 3)
        self.assertEqual(self.s.serving(a["id"])["steps"][0]["status"], "done")
        self.assertIn("ended", SERVING_STATUSES)
        self.assertNotIn("ended", SERVING_LIVE)
        self.assertEqual(len(SERVING_STATUSES), 14)
        with self.assertRaises(ValueError):
            self.s.update_serving(a["id"], status="bogus")
        with self.assertRaises(ValueError):
            self.s.update_serving(a["id"], api_key="x")

    def test_delete_endpoint_refuses_live_serving(self):
        ep = self.s.add_lambda_endpoint(dict(LAMBDA_CONFIG))
        sv = self._serving(ep)
        with self.assertRaises(InUse):
            self.s.delete_endpoint(ep["id"])
        self.s.update_serving(sv["id"], status="ended")
        self.s.delete_endpoint(ep["id"])
        self.assertIsNone(self.s.lambda_endpoint(ep["id"]))
        self.assertEqual(self.s.servings(), [])

    def test_probe_active(self):
        ep = self.s.add_lambda_endpoint(dict(LAMBDA_CONFIG))
        self.assertFalse(self.s.probe_active(ep["id"]))
        pr = self.s.add_probe(ep["id"], "v")
        self.assertTrue(self.s.probe_active(ep["id"]))
        self.s.update_probe(pr["id"], status="done", result={"ok": True})
        self.assertFalse(self.s.probe_active(ep["id"]))

    def test_no_key_columns(self):
        db = sqlite3.connect(":memory:")
        db.executescript(SCHEMA)
        for table in ("lambda_endpoints", "lambda_servings"):  # app_settings.key names a setting, never holds a secret
            for col in (r[1] for r in db.execute("PRAGMA table_info(%s)" % table)):
                if "key" in col:
                    self.assertIn(col, ("config_key", "host_key"))


if __name__ == "__main__":
    unittest.main()
