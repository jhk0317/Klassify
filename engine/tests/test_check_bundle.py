"""scripts/check_bundle.py fails when a built app holds set plaintext."""
import hashlib
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(ENGINE)


def _load():
    spec = importlib.util.spec_from_file_location("check_bundle", os.path.join(ROOT, "scripts", "check_bundle.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["check_bundle"] = mod
    spec.loader.exec_module(mod)
    return mod


cb = _load()
sys.path.insert(0, ENGINE)
from klass_app.sets import SET_PASSWORD  # noqa: E402

SEED = os.path.join(ENGINE, "data", "bench-4.3.1.db")
ZIP_REL = "bench/seed/v4.3.1/v4.3.1_set.zip"
TOOLS_MEMBER = "bench/seed/v4.3.1/v4.3.1_set/data/tools_v4.3.1.json"


def manifest():
    with open(os.path.join(ENGINE, "ENGINE_SOURCE.json"), encoding="utf-8") as f:
        return json.load(f)


def read_member(rel):
    base = ZIP_REL.rsplit("/", 1)[0] + "/"
    with zipfile.ZipFile(os.path.join(ENGINE, *ZIP_REL.split("/"))) as z:
        return z.read(rel[len(base):], pwd=SET_PASSWORD.encode())


class CheckBundleTest(unittest.TestCase):
    def setUp(self):
        self.app = os.path.join(tempfile.mkdtemp(), "Klassify.app")
        self.addCleanup(shutil.rmtree, os.path.dirname(self.app), True)
        self.res = os.path.join(self.app, "Contents", "Resources")
        os.makedirs(self.res)
        self.put("engine/klass_app/__main__.py", b"print(1)\n")

    def put(self, rel, data):
        path = os.path.join(self.res, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def members(self):
        info = manifest()["packed_sets"][ZIP_REL]["members"]
        return [m for m in info if not m.endswith(("tools_v4.3.1.json",))]

    def test_clean_bundle(self):
        self.assertEqual(cb.scan_bundle(self.app, ENGINE), [])

    def test_set_member_copy_is_found(self):
        self.put("engine/data/x.bin", read_member(self.members()[0]))
        found = cb.scan_bundle(self.app, ENGINE)
        self.assertEqual(len(found), 1)
        self.assertIn("x.bin", found[0])

    def test_lf_copy_of_a_crlf_member_is_found(self):
        for m in self.members():
            data = read_member(m)
            if b"\r\n" in data:
                self.put("engine/data/y.bin", data.replace(b"\r\n", b"\n"))
                self.assertEqual(len(cb.scan_bundle(self.app, ENGINE)), 1)
                return
        # no CRLF member in this set: build the case from an LF member instead
        data = read_member(self.members()[0]).replace(b"\r\n", b"\n")
        self.put("engine/data/y.bin", data.replace(b"\n", b"\r\n"))
        self.assertEqual(len(cb.scan_bundle(self.app, ENGINE)), 1)

    @unittest.skipUnless(os.path.isfile(SEED), "plaintext seed not built")
    def test_plaintext_seed_is_found(self):
        shutil.copy(SEED, os.path.join(self.res, "renamed.bin"))
        found = cb.scan_bundle(self.app, ENGINE)
        self.assertEqual(len(found), 1)
        self.assertIn("renamed.bin", found[0])

    def test_tools_member_is_exempt(self):
        self.put("engine/data/tools.json", read_member(TOOLS_MEMBER))
        self.assertEqual(cb.scan_bundle(self.app, ENGINE), [])

    def test_set_named_paths_are_found(self):
        self.put("engine/bench/seed/v4.3.1/v4.3.1_set/data/a.txt", b"a")
        self.put("engine/bench-4.3.1.db", b"b")
        self.assertEqual(len(cb.scan_bundle(self.app, ENGINE)), 2)

    def test_fails_closed_without_manifest(self):
        empty = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, empty, True)
        with self.assertRaises(cb.BundleCheckError):
            cb.scan_bundle(self.app, empty)

    def test_fails_closed_on_missing_app(self):
        with self.assertRaises(cb.BundleCheckError):
            cb.scan_bundle(os.path.join(self.app, "nope"), ENGINE)

    def test_unreadable_file_is_an_error(self):
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        self.put("engine/locked.bin", b"z")
        path = os.path.join(self.res, "engine", "locked.bin")
        os.chmod(path, 0)
        self.addCleanup(os.chmod, path, 0o600)
        with self.assertRaises(cb.BundleCheckError):
            cb.scan_bundle(self.app, ENGINE)

    def test_main_exit_codes(self):
        out = []
        self.assertEqual(cb.main([self.app], out=out.append), 0)
        self.assertEqual(out, ["clean"])
        self.put("engine/data/x.bin", read_member(self.members()[0]))
        self.assertEqual(cb.main([self.app], out=lambda s: None), 1)


if __name__ == "__main__":
    unittest.main()
