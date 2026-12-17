"""scripts/agentdojo_lock.py pins agentdojo and its dependencies; no test reaches the network."""
import hashlib
import importlib.util
import os
import re
import shutil
import tempfile
import unittest

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(ENGINE)
LOCK = os.path.join(ENGINE, "agentdojo_runner", "agentdojo-0.1.35.lock")


def _read(path, mode="r"):
    with open(path, mode) as f:
        return f.read()


def _load():
    spec = importlib.util.spec_from_file_location("agentdojo_lock", os.path.join(ROOT, "scripts", "agentdojo_lock.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


al = _load()


class WheelPinTest(unittest.TestCase):
    def test_wheel_pin_normalizes(self):
        self.assertEqual(al.wheel_pin("pydantic_core-2.50.5-cp312-cp312-macosx_11_0_arm64.whl"),
                         ("pydantic-core", "2.50.5"))
        self.assertEqual(al.wheel_pin("PyYAML-6.0.5-cp312-cp312-macosx_11_0_arm64.whl"), ("pyyaml", "6.0.5"))


class WriteLockTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.work, True)
        self.arm, self.x86 = os.path.join(self.work, "arm"), os.path.join(self.work, "x86")
        os.makedirs(self.arm)
        os.makedirs(self.x86)

    def _wheel(self, folder, name, data):
        with open(os.path.join(folder, name), "wb") as f:
            f.write(data)
        return hashlib.sha256(data).hexdigest()

    def test_write_lock_merges_both_arches(self):
        shared = self._wheel(self.arm, "cryptography-48.0.1-cp312-abi3-macosx_10_9_universal2.whl", b"uni")
        self._wheel(self.x86, "cryptography-48.0.1-cp312-abi3-macosx_10_9_universal2.whl", b"uni")
        h_arm = self._wheel(self.arm, "pydantic_core-2.5-cp312-cp312-macosx_11_0_arm64.whl", b"arm!")
        h_x86 = self._wheel(self.x86, "pydantic_core-2.5-cp312-cp312-macosx_10_12_x86_64.whl", b"x86")
        out = os.path.join(self.work, "x.lock")
        n = al.write_lock(out, "0.1.35", {"arm64": self.arm, "x86_64": self.x86}, "2026-12-17T00:00:00Z", 1234)
        self.assertEqual(n, 2)
        text = _read(out)
        self.assertIn("# platforms: macosx_13_0_arm64 macosx_13_0_x86_64", text)
        self.assertIn("# download-bytes: arm64=7 x86_64=6", text)
        self.assertIn("# installed-bytes: 1234", text)
        self.assertEqual(text.count("sha256:" + shared), 1)
        self.assertIn("sha256:" + h_arm, text)
        self.assertIn("sha256:" + h_x86, text)
        self.assertLess(text.index("cryptography==48.0.1"), text.index("pydantic-core==2.5"))
        self.assertEqual(len(re.findall(r"--hash=", text)), 3)

    def test_write_lock_refuses_mismatched_versions(self):
        self._wheel(self.arm, "cryptography-51.0.1-cp312-abi3-macosx_10_9_universal2.whl", b"a")
        self._wheel(self.x86, "cryptography-48.0.1-cp312-abi3-macosx_10_9_universal2.whl", b"b")
        with self.assertRaises(SystemExit):
            al.write_lock(os.path.join(self.work, "x.lock"), "0.1.35",
                          {"arm64": self.arm, "x86_64": self.x86}, "t", None)

    def test_write_lock_refuses_a_non_wheel(self):
        self._wheel(self.arm, "thing-1.0.tar.gz", b"a")
        with self.assertRaises(SystemExit):
            al.write_lock(os.path.join(self.work, "x.lock"), "0.1.35",
                          {"arm64": self.arm, "x86_64": self.x86}, "t", None)


class ConstraintTest(unittest.TestCase):
    def test_constraints_reach_file_command_and_header(self):
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        cons = os.path.join(work, "c.txt")
        al.write_constraints(cons, ["anthropic<1"], [("idna", "3.22")])
        self.assertEqual(_read(cons).split(), ["anthropic<1", "idna==3.22"])
        cmd = al.download_cmd("py", "macosx_13_0_arm64", "/d", "2026-12-17T00:00:00Z", cons)
        self.assertEqual(cmd[cmd.index("-c") + 1], cons)
        self.assertNotIn("-c", al.download_cmd("py", "p", "/d", "t", None))
        line = al.made_line("2026-12-17T00:00:00Z", ["anthropic<1"], 99)
        self.assertEqual(line, "python3 scripts/agentdojo_lock.py --prior-to 2026-12-17T00:00:00Z "
                               "--constraint 'anthropic<1' --installed-bytes 99")
        arm, x86 = os.path.join(work, "a"), os.path.join(work, "x")
        os.makedirs(arm)
        os.makedirs(x86)
        for d in (arm, x86):
            with open(os.path.join(d, "idna-3.22-py3-none-any.whl"), "wb") as f:
                f.write(b"i")
        out = os.path.join(work, "o.lock")
        al.write_lock(out, "0.1.35", {"arm64": arm, "x86_64": x86}, "T", None, ["anthropic<1"])
        self.assertIn("# made: python3 scripts/agentdojo_lock.py --prior-to T --constraint 'anthropic<1'\n",
                      _read(out))


class CommittedLockTest(unittest.TestCase):
    def test_committed_lock_shape(self):
        text = _read(LOCK)
        self.assertIn("agentdojo==0.1.35", text)
        self.assertIn("# platforms: macosx_13_0_arm64 macosx_13_0_x86_64", text)
        self.assertNotIn("/Users/", text)
        blocks = re.findall(r"^([A-Za-z0-9][^\s=]*)==(\S+) \\\n((?:    --hash=sha256:[0-9a-f]{64}(?: \\)?\n?)+)", text, re.M)
        reqs = [l for l in text.splitlines() if l and not l.startswith(("#", " "))]
        self.assertEqual(len(blocks), len(reqs))
        self.assertEqual(len(reqs), 70)
        names = [b[0] for b in blocks]
        self.assertEqual(names, sorted(names))
        self.assertNotIn("torch", names)
        self.assertNotIn("transformers", names)
        self.assertTrue([b for b in blocks if b[0] == "anthropic" and b[1].startswith("0.")])
        self.assertIn("--constraint 'anthropic<1'", text)
        self.assertIn(("cryptography", "48.0.1"), [(b[0], b[1]) for b in blocks])


if __name__ == "__main__":
    unittest.main()
