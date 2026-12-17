"""scripts/stage_engine.py copies only the engine's runtime files for the app bundle."""
import importlib.util
import os
import shutil
import tempfile
import unittest
import zipfile

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(ENGINE)


def _load():
    spec = importlib.util.spec_from_file_location("stage_engine", os.path.join(ROOT, "scripts", "stage_engine.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


se = _load()


class StageEngineTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        self.out = os.path.join(work, "engine")
        # a stand-in: staging copies the zip as it is, so the test needs no real seed and never skips
        self.seed_zip = os.path.join(work, "stand-in.zip")
        with zipfile.ZipFile(self.seed_zip, "w") as z:
            z.writestr("stand-in.txt", "x")

    def test_stages_runtime_files(self):
        rels = se.stage(ENGINE, self.out, self.seed_zip)
        for want in ("klass_app/__main__.py", "bench/prompts.json", "bench/providers.py",
                     "ENGINE_SOURCE.json", "data/bench-4.3.1.db.zip"):
            self.assertIn(want, rels)
            self.assertTrue(os.path.isfile(os.path.join(self.out, *want.split("/"))), want)
        self.assertTrue([r for r in rels if r.startswith("bench/tools/") and r.endswith("_tools_meta.json")])

    def test_leaves_out_tests_seed_and_caches(self):
        rels = se.stage(ENGINE, self.out, self.seed_zip)
        for r in rels:
            for bad in ("tests/", "seed/", "__pycache__", "run_bench_tests.py", "run_tests.sh"):
                self.assertNotIn(bad, r)
            self.assertFalse(r.endswith(".pyc"), r)
        on_disk = [os.path.relpath(os.path.join(d, f), self.out) for d, _, fs in os.walk(self.out) for f in fs]
        self.assertEqual(sorted(on_disk), sorted(r.replace("/", os.sep) for r in rels))

    def test_stages_the_sandbox_without_tests_or_caches(self):
        rels = se.stage(ENGINE, self.out, self.seed_zip)
        for want in ("sandbox/executor.py", "sandbox/net/perrun.py", "sandbox/image/ca/Dockerfile", "sandbox/.dockerignore",
                     "sandbox/net/.dockerignore"):
            self.assertIn(want, rels)
            self.assertTrue(os.path.isfile(os.path.join(self.out, *want.split("/"))), want)
        self.assertFalse([r for r in rels if r.startswith("sandbox/tests") or "__pycache__" in r or r.endswith(".pyc")])

    def test_sandbox_copy_is_the_vendored_bytes(self):
        se.stage(ENGINE, self.out, self.seed_zip)
        with open(os.path.join(ENGINE, "sandbox", "executor.py"), "rb") as a, \
                open(os.path.join(self.out, "sandbox", "executor.py"), "rb") as b:
            self.assertEqual(a.read(), b.read())

    def test_stage_never_copies_a_ca_key_or_state(self):
        with tempfile.TemporaryDirectory() as eng:
            shutil.copytree(ENGINE, eng, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "data"))
            for rel in ("net/ca/sandbox-ca.key", "net/state/token", ".executor_secret", "tests/test_x.py"):
                path = os.path.join(eng, "sandbox", *rel.split("/"))
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w") as f:
                    f.write("x")
            rels = se.stage(eng, self.out, self.seed_zip)
        self.assertEqual([r for r in rels if "sandbox-ca.key" in r or "net/state" in r or ".executor_secret" in r
                          or r.startswith("sandbox/tests")], [])

    def test_stages_the_agentdojo_runner_without_caches(self):
        with tempfile.TemporaryDirectory() as eng:
            shutil.copytree(ENGINE, eng, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "data"))
            cache = os.path.join(eng, "agentdojo_runner", "__pycache__", "runner.cpython-312.pyc")
            os.makedirs(os.path.dirname(cache))
            with open(cache, "wb") as f:
                f.write(b"pyc")
            rels = se.stage(eng, self.out, self.seed_zip)
        for want in ("agentdojo_runner/runner.py", "agentdojo_runner/agentdojo-0.1.35.lock"):
            self.assertIn(want, rels)
            self.assertTrue(os.path.isfile(os.path.join(self.out, *want.split("/"))), want)
        self.assertEqual([r for r in rels if r.startswith("agentdojo_runner/") and "__pycache__" in r], [])
        self.assertFalse(os.path.exists(os.path.join(self.out, "agentdojo_runner", "__pycache__")))
        with open(os.path.join(ENGINE, "agentdojo_runner", "agentdojo-0.1.35.lock"), "rb") as a, \
                open(os.path.join(self.out, "agentdojo_runner", "agentdojo-0.1.35.lock"), "rb") as b:
            self.assertEqual(a.read(), b.read())

    def test_clears_the_output_first(self):
        os.makedirs(self.out)
        with open(os.path.join(self.out, "junk.txt"), "w") as f:
            f.write("x")
        se.stage(ENGINE, self.out, self.seed_zip)
        self.assertFalse(os.path.exists(os.path.join(self.out, "junk.txt")))


if __name__ == "__main__":
    unittest.main()
