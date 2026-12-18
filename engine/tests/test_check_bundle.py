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

ZIP_REL = "bench/seed/v4.3.1/v4.3.1_set.zip"
TOOLS_MEMBER = "bench/seed/v4.3.1/v4.3.1_set/data/tools_v4.3.1.json"


REQUIRED = ("engine/sandbox/executor.py", "engine/sandbox/net/perrun.py", "engine/sandbox/image/ca/Dockerfile",
            "engine/agentdojo_runner/runner.py", "engine/agentdojo_runner/agentdojo-0.1.35.lock")


HELPER = "engine/klass_app/lambda_remote.sh"
with open(os.path.join(ENGINE, "klass_app", "lambda_remote.sh"), "rb") as _f:
    HELPER_BYTES = _f.read()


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
        self.put(HELPER, HELPER_BYTES)
        for rel in REQUIRED:
            self.put(rel, b"# vendored\n")
        self.seed = os.path.join(os.path.dirname(self.app), "fake-seed.db")
        with open(self.seed, "wb") as f:
            f.write(b"SQLite format 3\0 fake seed contents\n")

    def fake_engine(self, members):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "ENGINE_SOURCE.json"), "w") as f:
            json.dump({"packed_sets": {"bench/seed/v9/v9_set.zip": {"sha256": "0", "members": members}}}, f)
        os.makedirs(os.path.join(d, "klass_app"))
        with open(os.path.join(d, "klass_app", "lambda_remote.sh"), "wb") as f:
            f.write(HELPER_BYTES)
        return d

    def test_missing_seed_is_an_error(self):
        with self.assertRaises(cb.BundleCheckError):
            cb.scan_bundle(self.app, ENGINE, seed_path=os.path.join(self.app, "no-such-seed.db"))

    def put(self, rel, data):
        path = os.path.join(self.res, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def members(self):
        info = manifest()["packed_sets"][ZIP_REL]["members"]
        return [m for m in info if not m.endswith(("tools_v4.3.1.json",))]

    def test_clean_bundle(self):
        self.assertEqual(cb.scan_bundle(self.app, ENGINE, seed_path=self.seed), [])

    def test_set_member_copy_is_found(self):
        self.put("engine/data/x.bin", read_member(self.members()[0]))
        found = cb.scan_bundle(self.app, ENGINE, seed_path=self.seed)
        self.assertEqual(len(found), 1)
        self.assertIn("x.bin", found[0])

    def test_lf_copy_of_a_crlf_member_is_found(self):
        crlf = b"row one\r\nrow two\r\n"
        engine = self.fake_engine({"bench/seed/v9/v9_set/data/a.jsonl": hashlib.sha256(crlf).hexdigest()})
        self.put("engine/data/y.bin", crlf.replace(b"\r\n", b"\n"))
        found = cb.scan_bundle(self.app, engine, seed_path=self.seed)
        self.assertEqual(len(found), 1)
        self.assertIn("y.bin", found[0])

    def test_plaintext_seed_is_found(self):
        shutil.copy(self.seed, os.path.join(self.res, "renamed.bin"))
        found = cb.scan_bundle(self.app, ENGINE, seed_path=self.seed)
        self.assertEqual(len(found), 1)
        self.assertIn("renamed.bin", found[0])

    def test_tools_member_is_exempt(self):
        self.put("engine/data/tools.json", read_member(TOOLS_MEMBER))
        self.assertEqual(cb.scan_bundle(self.app, ENGINE, seed_path=self.seed), [])

    def test_set_named_paths_are_found(self):
        self.put("engine/bench/seed/v4.3.1/v4.3.1_set/data/a.txt", b"a")
        self.put("engine/bench-4.3.1.db", b"b")
        self.assertEqual(len(cb.scan_bundle(self.app, ENGINE, seed_path=self.seed)), 2)

    def test_missing_sandbox_files_are_problems(self):
        for rel in REQUIRED:
            os.remove(os.path.join(self.res, *rel.split("/")))
            found = cb.scan_bundle(self.app, ENGINE, seed_path=self.seed)
            self.assertEqual(len([p for p in found if "missing" in p and rel in p]), 1, (rel, found))
            self.put(rel, b"# vendored\n")
        self.assertEqual(cb.scan_bundle(self.app, ENGINE, seed_path=self.seed), [])

    def test_required_agentdojo_files(self):
        self.assertEqual(cb.REQUIRED_AGENTDOJO,
                         ("engine/agentdojo_runner/runner.py", "engine/agentdojo_runner/agentdojo-0.1.35.lock"))

    def test_bundle_without_the_agentdojo_lock_is_rejected(self):
        os.remove(os.path.join(self.res, "engine", "agentdojo_runner", "agentdojo-0.1.35.lock"))
        self.assertEqual(cb.scan_bundle(self.app, ENGINE, seed_path=self.seed),
                         ["engine/agentdojo_runner/agentdojo-0.1.35.lock\tmissing from the bundle"])
        out = []
        self.assertEqual(cb.main([self.app, "--seed", self.seed], out=out.append), 1)
        self.assertIn("engine/agentdojo_runner/agentdojo-0.1.35.lock\tmissing from the bundle", out)

    def test_bundle_needs_the_remote_helper(self):
        os.remove(os.path.join(self.res, *HELPER.split("/")))
        self.assertEqual(cb.scan_bundle(self.app, ENGINE, seed_path=self.seed), [HELPER + "\tmissing from the bundle"])
        self.put(HELPER, HELPER_BYTES + b"# changed\n")
        self.assertEqual(cb.scan_bundle(self.app, ENGINE, seed_path=self.seed), [HELPER + "\tdiffers from the source"])
        out = []
        self.assertEqual(cb.main([self.app, "--seed", self.seed], out=out.append), 1)
        self.assertIn(HELPER + "\tdiffers from the source", out)

    def test_bundle_rejects_test_fakes(self):
        for name in ("fake_ssh.py", "fake_lambda_api.py", "fake_hf.py", "fake_vllm.py"):
            rel = "engine/tests/" + name
            self.put(rel, b"# a test fake\n")
            self.assertEqual(cb.scan_bundle(self.app, ENGINE, seed_path=self.seed), ["Contents/Resources/" + rel + "\ttest fake"], name)
            os.remove(os.path.join(self.res, *rel.split("/")))
        self.assertEqual(cb.scan_bundle(self.app, ENGINE, seed_path=self.seed), [])

    def test_ca_key_is_a_problem(self):
        self.put("engine/sandbox/net/ca/sandbox-ca.key", b"-----BEGIN PRIVATE KEY-----\n")
        found = cb.scan_bundle(self.app, ENGINE, seed_path=self.seed)
        self.assertEqual(len(found), 1)
        self.assertIn("sandbox-ca.key", found[0])

    def test_ca_key_anywhere_is_a_problem(self):
        self.put("elsewhere/sandbox-ca.key", b"k")
        self.assertEqual(len(cb.scan_bundle(self.app, ENGINE, seed_path=self.seed)), 1)

    def test_executor_secret_is_a_problem(self):
        self.put("engine/sandbox/.executor_secret", b"s")
        found = cb.scan_bundle(self.app, ENGINE, seed_path=self.seed)
        self.assertEqual(len(found), 1)
        self.assertIn(".executor_secret", found[0])

    def test_net_state_dir_is_a_problem(self):
        self.put("engine/sandbox/net/state/token", b"t")
        found = cb.scan_bundle(self.app, ENGINE, seed_path=self.seed)
        self.assertTrue(found)
        self.assertIn("net/state", found[0])

    def test_the_ca_certificate_is_allowed(self):
        self.put("engine/sandbox/net/ca/sandbox-ca.crt", b"cert")
        self.assertEqual(cb.scan_bundle(self.app, ENGINE, seed_path=self.seed), [])

    def test_fails_closed_without_manifest(self):
        empty = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, empty, True)
        with self.assertRaises(cb.BundleCheckError):
            cb.scan_bundle(self.app, empty, seed_path=self.seed)

    def test_fails_closed_on_missing_app(self):
        with self.assertRaises(cb.BundleCheckError):
            cb.scan_bundle(os.path.join(self.app, "nope"), ENGINE, seed_path=self.seed)

    def test_unreadable_file_is_an_error(self):
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        self.put("engine/locked.bin", b"z")
        path = os.path.join(self.res, "engine", "locked.bin")
        os.chmod(path, 0)
        self.addCleanup(os.chmod, path, 0o600)
        with self.assertRaises(cb.BundleCheckError):
            cb.scan_bundle(self.app, ENGINE, seed_path=self.seed)

    def test_main_exit_codes(self):
        out = []
        self.assertEqual(cb.main([self.app, "--seed", self.seed], out=out.append), 0)
        self.assertEqual(out, ["clean"])
        self.put("engine/data/x.bin", read_member(self.members()[0]))
        self.assertEqual(cb.main([self.app, "--seed", self.seed], out=lambda s: None), 1)


if __name__ == "__main__":
    unittest.main()
