"""The vendored engine under engine/bench is exactly what scripts/sync_engine.py recorded."""
import hashlib
import importlib.util
import json
import os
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

    def test_scorecard_counts_toward_engine_version(self):
        self.assertTrue(_sync_module().is_scoring("bench/scorecard.py"))
        self.assertIn("bench/scorecard.py", _manifest()["files"])


if __name__ == "__main__":
    unittest.main()
