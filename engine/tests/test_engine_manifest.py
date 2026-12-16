"""The vendored engine under engine/bench is exactly what scripts/sync_engine.py recorded."""
import hashlib
import importlib.util
import json
import os
import sys
import unittest

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(ENGINE)
MANIFEST = os.path.join(ENGINE, "ENGINE_SOURCE.json")


def _sync_module():
    spec = importlib.util.spec_from_file_location("sync_engine", os.path.join(ROOT, "scripts", "sync_engine.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _manifest():
    with open(MANIFEST, encoding="utf-8") as f:
        return json.load(f)


def _sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class EngineManifestTest(unittest.TestCase):
    def test_files_match_manifest(self):
        files = _manifest()["files"]
        self.assertTrue(files)
        for rel, digest in files.items():
            path = os.path.join(ENGINE, rel)
            self.assertTrue(os.path.isfile(path), rel)
            self.assertEqual(_sha256(path), digest, rel)

    def test_no_unlisted_python(self):
        files = set(_manifest()["files"])
        for dirpath, dirnames, filenames in os.walk(os.path.join(ENGINE, "bench")):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for name in filenames:
                if name.endswith(".py"):
                    rel = os.path.relpath(os.path.join(dirpath, name), ENGINE)
                    self.assertIn(rel, files)

    def test_engine_version_recomputes(self):
        m = _manifest()
        self.assertEqual(_sync_module().engine_version(m["files"]), m["engine_version"])
        self.assertTrue(m["engine_version"].startswith("engine-"))

    def test_sandbox_files_match_manifest(self):
        sb = _manifest()["sandbox"]
        self.assertTrue(sb["files"])
        for rel, digest in sb["files"].items():
            path = os.path.join(ENGINE, "sandbox", *rel.split("/"))
            self.assertTrue(os.path.isfile(path), rel)
            self.assertEqual(_sha256(path), digest, rel)

    def test_no_unlisted_sandbox_file(self):
        listed = set(_manifest()["sandbox"]["files"])
        found = set()
        for dirpath, dirnames, filenames in os.walk(os.path.join(ENGINE, "sandbox")):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for name in filenames:
                found.add(os.path.relpath(os.path.join(dirpath, name), os.path.join(ENGINE, "sandbox")).replace(os.sep, "/"))
        self.assertEqual(found, listed)

    def test_sandbox_source_hash_recomputes_and_never_touches_engine_version(self):
        m = _manifest()
        sync = _sync_module()
        self.assertEqual(sync.sandbox_source_hash(m["sandbox"]["files"]), m["sandbox"]["source_hash"])
        self.assertFalse([p for p in m["files"] if p.startswith("sandbox/")])
        for left_out in ("net/ca/sandbox-ca.key", "net/isolate.py", "build.sh", "net/make_ca.sh", ".executor_secret"):
            self.assertNotIn(left_out, m["sandbox"]["files"])
        self.assertFalse([p for p in m["sandbox"]["files"] if p.startswith(("tests/", "net/state/", "net/ca/"))])
        for must in ("executor.py", "net/perrun.py", "image/ca/Dockerfile", ".dockerignore", "net/.dockerignore"):
            self.assertIn(must, m["sandbox"]["files"])

    def test_seed_reads_the_sandbox_source_hash_from_the_manifest(self):
        sys.path.insert(0, ENGINE)
        from klass_app import seed
        self.assertEqual(seed.sandbox_source_hash(), _manifest()["sandbox"]["source_hash"])

    def test_scorecard_counts_toward_engine_version(self):
        self.assertTrue(_sync_module().is_scoring("bench/scorecard.py"))
        self.assertIn("bench/scorecard.py", _manifest()["files"])


if __name__ == "__main__":
    unittest.main()
