"""scripts/stage_engine.py copies only the engine's runtime files for the app bundle."""
import importlib.util
import os
import shutil
import tempfile
import unittest

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(ENGINE)
SEED_ZIP = os.path.join(ENGINE, "data", "bench-4.3.1.db.zip")


def _load():
    spec = importlib.util.spec_from_file_location("stage_engine", os.path.join(ROOT, "scripts", "stage_engine.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


se = _load()


@unittest.skipUnless(os.path.isfile(SEED_ZIP), "run npm run engine:seed && npm run engine:seed:pack first")
class StageEngineTest(unittest.TestCase):
    def setUp(self):
        self.out = os.path.join(tempfile.mkdtemp(), "engine")
        self.addCleanup(shutil.rmtree, os.path.dirname(self.out), True)

    def test_stages_runtime_files(self):
        rels = se.stage(ENGINE, self.out, SEED_ZIP)
        for want in ("klass_app/__main__.py", "bench/prompts.json", "bench/providers.py",
                     "ENGINE_SOURCE.json", "data/bench-4.3.1.db.zip"):
            self.assertIn(want, rels)
            self.assertTrue(os.path.isfile(os.path.join(self.out, *want.split("/"))), want)
        self.assertTrue([r for r in rels if r.startswith("bench/tools/") and r.endswith("_tools_meta.json")])

    def test_leaves_out_tests_seed_and_caches(self):
        rels = se.stage(ENGINE, self.out, SEED_ZIP)
        for r in rels:
            for bad in ("tests/", "seed/", "__pycache__", "run_bench_tests.py", "run_tests.sh"):
                self.assertNotIn(bad, r)
            self.assertFalse(r.endswith(".pyc"), r)
        on_disk = [os.path.relpath(os.path.join(d, f), self.out) for d, _, fs in os.walk(self.out) for f in fs]
        self.assertEqual(sorted(on_disk), sorted(r.replace("/", os.sep) for r in rels))

    def test_clears_the_output_first(self):
        os.makedirs(self.out)
        with open(os.path.join(self.out, "junk.txt"), "w") as f:
            f.write("x")
        se.stage(ENGINE, self.out, SEED_ZIP)
        self.assertFalse(os.path.exists(os.path.join(self.out, "junk.txt")))


if __name__ == "__main__":
    unittest.main()
