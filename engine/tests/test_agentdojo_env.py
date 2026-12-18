"""klass_app.agentdojo_env: the AgentDojo environment installed, checked and removed, all on the fake Python
(tests/fake_agentdojo_python.py). No test makes a real venv, runs a real pip or reaches PyPI."""
import copy
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from klass_app import agentdojo_env as ae
from tests import fake_agentdojo_python as fake
from tests import agentdojo_platform

GUARD = "/nonexistent/klassify-tests-python"
LIVE = os.environ.get("KLASS_AGENTDOJO_LIVE") == "1"
PIP_FLAGS = ["-m", "pip", "install", "--isolated", "--no-cache-dir", "--disable-pip-version-check", "--no-input",
             "--require-hashes", "--no-deps", "--only-binary", ":all:", "-r"]
PROBE = ["-I", "-c"]

# A library-validation refusal as the runner's stderr keeps it whole: "code signature" comes after two long paths,
# past the 300 characters the check_failed message keeps (ruling R2).
_SO = ("/private/var/klassify-data/Library/Application Support/Klassify/agentdojo/env-0.1.35/lib/python3.12/"
       "site-packages/pydantic_core/_pydantic_core.cpython-312-darwin.so")
SIGNATURE_LINE = ("ImportError: dlopen(%s, 0x0002): tried: '%s' (code signature in <5A3E7C1D> '%s' not valid for use "
                  "in process: mapping process and mapped file (non-platform) have different Team IDs)"
                  % (_SO, _SO, _SO))


def _with_slack_injections(numbers):
    check = copy.deepcopy(fake.CHECK)
    check["suites"]["slack"]["injection_tasks"] = ["injection_task_%d" % n for n in numbers]
    return check


def wait_for(fn, timeout=10.0):
    """fn()'s first truthy answer, polling; None after timeout."""
    end = time.monotonic() + timeout
    while True:
        got = fn()
        if got or time.monotonic() > end:
            return got
        time.sleep(0.02)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="klass-agentdojo-env-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.data = self.folder()
        self.calls_file = os.path.join(self.tmp, "calls.jsonl")

    def folder(self):
        return tempfile.mkdtemp(dir=self.tmp)

    def python(self, **state):
        """A fake base Python with this state; every call is recorded in self.calls_file."""
        state.setdefault("calls_file", self.calls_file)
        return fake.install(self.folder(), state)

    def env(self, data=None, **kw):
        e = ae.AgentDojoEnv(data or self.data, **kw)
        self.addCleanup(e.cancel)
        return e

    @staticmethod
    def env_dir(data):
        return os.path.join(data, "agentdojo", "env-0.1.35")

    def calls(self, probe=False):
        if not os.path.exists(self.calls_file):
            return []
        with open(self.calls_file, encoding="utf-8") as f:
            calls = [json.loads(line) for line in f if line.strip()]
        return calls if probe else [c for c in calls if c["argv"][:2] != PROBE]

    def install_and_wait(self, env, again=False, timeout=20.0):
        """install(again), then the status once on_done has fired; the states on_done gave are in self.ends."""
        ended = threading.Event()
        ends = self.ends = []  # this call's callback writes here, an earlier call's to its own list

        def done(state):
            ends.append(state)
            ended.set()

        env.on_done(done)
        env.install(again)
        self.assertTrue(ended.wait(timeout), "the install did not end")
        return env.status()


class InstallTest(Base):
    def test_install_steps_in_order_then_ready(self):
        py = self.python()
        env = self.env(base=py)
        ended = threading.Event()
        ends = []
        env.on_done(lambda state: (ends.append(state), ended.set()))
        first = env.install()
        self.assertEqual(first["state"], "installing")
        self.assertEqual((first["steps"], first["version"], first["benchmark"]), (3, "0.1.35", "v1.2.2"))
        self.assertTrue(ended.wait(20))
        st = env.status()
        self.assertEqual(st["state"], "ready", st)
        self.assertEqual(ends, ["ready"])

        env_dir = self.env_dir(self.data)
        env_py = os.path.join(env_dir, "bin", "python3")
        self.assertEqual([(c["exe"], c["argv"]) for c in self.calls()], [
            (py, ["-m", "venv", "--clear", env_dir]),
            (env_py, PIP_FLAGS + [ae.LOCK_PATH]),
            (env_py, ["-I", ae.RUNNER_PATH, "check"]),
        ])
        self.assertEqual(env.python(), env_py)
        self.assertTrue(env.ready())
        self.assertEqual(env.suites()["slack"]["injection_tasks"], ["injection_task_%d" % n for n in range(1, 6)])
        self.assertEqual(len(env.suites()["workspace"]["user_tasks"]), 40)
        self.assertGreater(st["size_bytes"], 0)
        self.assertEqual(st["python"], "3.12.16")
        self.assertTrue(st["installed_at"])
        self.assertEqual((st["step"], st["step_name"], st["packages"], st["reason"], st["detail"]),
                         (None, None, None, None, None))
        self.assertEqual(st["counts"]["injection_cases"], 949)
        self.assertEqual(st["counts"]["user_tasks"], 97)
        self.assertEqual(st["counts"]["suites"]["slack"], {"user_tasks": 21, "injection_tasks": 5, "cases": 105})
        info = ae.lock_info()
        self.assertEqual(st["estimate"]["installed_bytes"], info["installed_bytes"])
        self.assertIn(st["estimate"]["download_bytes"], info["download_bytes"].values())

        with open(os.path.join(env_dir, "klassify.json"), encoding="utf-8") as f:
            marker = json.load(f)
        self.assertEqual(set(marker), {"agentdojo", "benchmark", "lock_sha256", "python", "base_python", "suites",
                                       "installed_at", "size_bytes"})
        self.assertEqual((marker["agentdojo"], marker["benchmark"], marker["python"], marker["base_python"]),
                         ("0.1.35", "v1.2.2", "3.12.16", py))
        self.assertEqual(marker["lock_sha256"], info["sha256"])
        self.assertEqual(marker["size_bytes"], st["size_bytes"])
        self.assertFalse(os.path.exists(os.path.join(self.data, "agentdojo", "state.json")))

    def test_progress_counts_collecting_lines(self):
        env = self.env(base=self.python(pip_seconds=2))
        env.install()

        def pip_with_progress():
            st = env.status()
            return st if st["step_name"] == "pip" and st["packages"] and st["packages"]["done"] > 0 else None

        seen = wait_for(pip_with_progress)
        self.assertIsNotNone(seen, "no pip progress was seen")
        total = ae.lock_info()["requirements"]
        self.assertEqual((seen["state"], seen["step"], seen["steps"]), ("installing", 2, 3))
        self.assertEqual(seen["packages"]["total"], total)
        self.assertLessEqual(seen["packages"]["done"], total)
        self.assertEqual(wait_for(lambda: env.status()["state"] == "ready", 20), True)

    def test_failure_reasons(self):
        bad_count = _with_slack_injections(range(1, 5))
        bad_version = dict(copy.deepcopy(fake.CHECK), agentdojo="0.1.34")
        signature_failed = {"event": "check_failed", "type": "ImportError",
                            "message": SIGNATURE_LINE[len("ImportError: "):][:300]}
        self.assertNotIn("code signature", signature_failed["message"])
        cases = [
            ("hash", dict(pip_exit=1, pip_log=(
                "Collecting agentdojo==0.1.35 (from -r agentdojo-0.1.35.lock (line 6))\n"
                "ERROR: THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE. If you have updated the "
                "package versions, please update the hashes. Otherwise, examine the package contents carefully; "
                "someone may have tampered with them.\n"
                "    agentdojo==0.1.35 from https://files.pythonhosted.org/packages/agentdojo-0.1.35-py3-none-any"
                ".whl:\n"
                "        Expected sha256 364bea4219716b716bf639f504d195943f7f6a5535d312ca41d7098704a2affd\n"
                "             Got        0000000000000000000000000000000000000000000000000000000000000000"))),
            ("disk", dict(pip_exit=1, pip_log=(
                "Collecting agentdojo==0.1.35 (from -r agentdojo-0.1.35.lock (line 6))\n"
                "ERROR: Could not install packages due to an OSError: [Errno 28] No space left on device"))),
            ("network", dict(pip_exit=1, pip_log=(
                "WARNING: Retrying (Retry(total=4, connect=None, read=None, redirect=None, status=None)) after "
                "connection broken by 'NewConnectionError('<pip._vendor.urllib3.connection.HTTPSConnection object at "
                "0x104>: Failed to establish a new connection: [Errno 8] nodename nor servname provided, or not "
                "known')': /simple/agentdojo/\n"
                "ERROR: Could not find a version that satisfies the requirement agentdojo==0.1.35 (from versions: "
                "none)"))),
            ("python", dict(venv_exit=1, venv_log=(
                "Error: Command '['/tmp/env/bin/python3', '-m', 'ensurepip', '--upgrade', '--default-pip']' returned "
                "non-zero exit status 1.\nThe virtual environment was not created successfully because ensurepip is "
                "not available."))),
            ("signature", dict(check_exit=1, check=signature_failed, check_stderr=(
                "Traceback (most recent call last):\n  File \"runner.py\", line 230, in check\n" + SIGNATURE_LINE))),
            ("check", dict(check=bad_count)),
            ("check", dict(check=bad_version)),
            ("check", dict(check=None, check_exit=1, check_stderr="Fatal Python error: init_import_site")),
            ("other", dict(pip_exit=1, pip_log="ERROR: something pip has never said before")),
        ]
        for reason, state in cases:
            with self.subTest(reason=reason, state=sorted(state)):
                data = self.folder()
                env = self.env(data, base=self.python(**state))
                st = self.install_and_wait(env)
                self.assertEqual((st["state"], st["reason"]), ("failed", reason), st)
                self.assertEqual(self.ends, ["failed"])
                self.assertTrue(st["detail"])
                self.assertLessEqual(len(st["detail"]), 400)
                self.assertFalse(os.path.exists(self.env_dir(data)), "the env folder was left")
                self.assertFalse(env.ready())
                with open(os.path.join(data, "agentdojo", "state.json"), encoding="utf-8") as f:
                    saved = json.load(f)
                self.assertEqual(set(saved), {"failed_at", "reason", "detail"})
                self.assertEqual((saved["reason"], saved["detail"]), (reason, st["detail"]))

    def test_check_detail_names_what_was_wrong(self):
        env = self.env(base=self.python(check=_with_slack_injections(range(1, 5))))
        st = self.install_and_wait(env)
        self.assertEqual(st["reason"], "check")
        self.assertIn("slack", st["detail"])
        env2 = self.env(self.folder(), base=self.python(check_exit=1, check_stderr=SIGNATURE_LINE, check={
            "event": "check_failed", "type": "ImportError", "message": SIGNATURE_LINE[:300]}))
        st2 = self.install_and_wait(env2)
        self.assertEqual(st2["reason"], "signature")
        self.assertIn("different Team IDs", st2["detail"])

    def test_cancel_removes_folder(self):
        env = self.env(base=self.python(pip_seconds=30))
        env.install()
        self.assertTrue(wait_for(lambda: env.status()["step_name"] == "pip"))
        self.assertEqual(env.remove()["state"], "installing")  # remove waits for no install
        self.assertTrue(os.path.isdir(self.env_dir(self.data)))
        started = time.monotonic()
        env.cancel()
        st = wait_for(lambda: (lambda s: s if s["state"] != "installing" else None)(env.status()), 2.0)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertIsNotNone(st, "still installing 2 s after cancel")
        self.assertEqual((st["state"], st["reason"]), ("failed", "cancelled"))
        self.assertFalse(os.path.exists(self.env_dir(self.data)))
        self.assertFalse(env.ready())

    def test_reinstall_only_when_asked_on_a_ready_env(self):
        env = self.env(base=self.python())
        self.assertEqual(self.install_and_wait(env)["state"], "ready")
        venvs = lambda: [c for c in self.calls() if c["argv"][:2] == ["-m", "venv"]]  # noqa: E731
        self.assertEqual(env.install()["state"], "ready")
        time.sleep(0.2)
        self.assertEqual(len(venvs()), 1)
        st = self.install_and_wait(env, again=True)
        self.assertEqual((st["state"], self.ends), ("ready", ["ready"]))
        self.assertEqual(len(venvs()), 2)


class StateTest(Base):
    def test_unavailable_old_python(self):
        env = self.env(base=self.python(python="3.9.6"))
        with self.assertRaises(ae.EnvUnavailable) as cm:
            env.install()
        self.assertEqual(cm.exception.reason, "python")
        st = env.status()
        self.assertEqual((st["state"], st["reason"], st["python"]), ("unavailable", "python", "3.9.6"))
        # status() first: the probe runs in the background, and the state follows once it answers
        env2 = self.env(self.folder(), base=self.python(python="3.9.6"))
        st2 = wait_for(lambda: (lambda s: s if s["state"] == "unavailable" else None)(env2.status()))
        self.assertEqual((st2["state"], st2["reason"]), ("unavailable", "python"))
        self.assertEqual(self.calls(), [])  # no venv, pip or check

    def test_status_never_waits_on_the_probe(self):
        py = self.python()
        self.assertEqual(self.install_and_wait(self.env(base=py))["state"], "ready")
        fake.edit(os.path.join(os.path.dirname(py), "state.json"), lambda st: st.update(probe_seconds=3))
        env = self.env(base=py)  # a new engine: its probe has not run
        started = time.monotonic()
        st = env.status()
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(st["state"], "ready")  # the marker decides until the probe answers

    def test_failed_probe_is_failed_python_and_install_asks_again(self):
        py = self.python(python="not a version")
        env = self.env(base=py)
        st = wait_for(lambda: (lambda s: s if s["state"] != "none" else None)(env.status()))
        self.assertEqual((st["state"], st["reason"]), ("failed", "python"))
        self.assertTrue(st["detail"])
        self.assertEqual(env.install()["state"], "failed")  # asked again, failed again: no install starts
        self.assertEqual(self.calls(), [])
        fake.edit(os.path.join(os.path.dirname(py), "state.json"), lambda s: s.update(python="3.12.16"))
        self.assertEqual(self.install_and_wait(env)["state"], "ready")

    def test_unavailable_platform(self):
        lock = os.path.join(self.tmp, "riscv.lock")
        with open(ae.LOCK_PATH, encoding="utf-8") as f:
            text = f.read()
        with open(lock, "w", encoding="utf-8") as f:
            f.write(text.replace("# platforms: macosx_13_0_arm64 macosx_13_0_x86_64",
                                 "# platforms: macosx_13_0_riscv64"))
        env = self.env(base=self.python(), lock_path=lock)
        st = env.status()
        self.assertEqual((st["state"], st["reason"]), ("unavailable", "platform"))
        with self.assertRaises(ae.EnvUnavailable) as cm:
            env.install()
        self.assertEqual(cm.exception.reason, "platform")
        self.assertEqual(self.calls(probe=True), [])

    def test_stale_when_lock_changes(self):
        lock = os.path.join(self.tmp, "copy.lock")
        shutil.copyfile(ae.LOCK_PATH, lock)
        env = self.env(base=self.python(), lock_path=lock)
        self.assertEqual(self.install_and_wait(env)["state"], "ready")
        with open(lock, "a", encoding="utf-8") as f:
            f.write("# one more line\n")
        st = env.status()
        self.assertEqual(st["state"], "stale")
        self.assertGreater(st["size_bytes"], 0)
        self.assertFalse(env.ready())
        self.assertEqual(self.install_and_wait(env)["state"], "ready")  # stale installs again without `again`
        os.remove(env.python())
        self.assertEqual(env.status()["state"], "stale")  # the marker is there, its Python is not

    def test_remove_and_old_versions(self):
        old = os.path.join(self.data, "agentdojo", "env-0.1.34")
        os.makedirs(old)
        with open(os.path.join(old, "klassify.json"), "w", encoding="utf-8") as f:
            json.dump({"agentdojo": "0.1.34"}, f)
        env = self.env(base=self.python())
        self.assertTrue(os.path.isdir(old))  # a finished older install is kept until this one is ready
        self.assertEqual(self.install_and_wait(env)["state"], "ready")
        self.assertFalse(os.path.exists(old))
        st = env.remove()
        self.assertEqual(st["state"], "none")
        self.assertFalse(os.path.exists(self.env_dir(self.data)))
        self.assertEqual(env.suites(), {})

    def test_remove_clears_a_failure(self):
        env = self.env(base=self.python(pip_exit=1, pip_log="No space left on device"))
        self.assertEqual(self.install_and_wait(env)["reason"], "disk")
        self.assertEqual(env.remove()["state"], "none")

    def test_unmarked_env_folders_are_removed_at_start_and_before_install(self):
        root = os.path.join(self.data, "agentdojo")
        cut = os.path.join(root, "env-0.1.35")  # an install cut off by a quit: no marker
        os.makedirs(os.path.join(cut, "lib"))
        kept = os.path.join(root, "env-0.1.34")
        os.makedirs(kept)
        with open(os.path.join(kept, "klassify.json"), "w", encoding="utf-8") as f:
            json.dump({}, f)
        env = self.env(base=self.python(pip_exit=1, pip_log="ERROR: no"))
        self.assertFalse(os.path.exists(cut))
        self.assertTrue(os.path.isdir(kept))
        self.assertEqual(env.status()["state"], "none")
        later = os.path.join(root, "env-0.1.33")
        os.makedirs(later)
        self.assertEqual(self.install_and_wait(env)["state"], "failed")
        self.assertFalse(os.path.exists(later))  # removed before the install, which then failed
        self.assertTrue(os.path.isdir(kept))  # a failed install removes only its own folder

    def test_children_get_no_engine_secrets(self):
        secrets = {"KLASS_ENGINE_TOKEN": "fake-engine-token-0001", "OPENROUTER_KEY": "fake-agentdojo-key-0001",
                   "KLASS_AGENTDOJO_KEY": "fake-agentdojo-key-0001", "PYTHONPATH": "/somewhere"}
        with mock.patch.dict(os.environ, dict(secrets, HTTPS_PROXY="http://127.0.0.1:9")):
            env = self.env(base=self.python())
            self.assertEqual(self.install_and_wait(env)["state"], "ready")
        calls = self.calls(probe=True)
        self.assertEqual(len(calls), 4)  # probe, venv, pip, check
        for call in calls:
            with self.subTest(argv=call["argv"][:3]):
                self.assertFalse(set(secrets) & set(call["env"]), call["env"])
                self.assertIn("PYTHONNOUSERSITE", call["env"])
                self.assertIn("HTTPS_PROXY", call["env"])

    @unittest.skipIf(LIVE, "KLASS_AGENTDOJO_LIVE=1 lifts the guard")
    def test_tests_never_use_a_real_python(self):
        self.assertEqual(os.environ.get("KLASS_AGENTDOJO_PYTHON"), GUARD)
        self.assertEqual(ae.base_python(), GUARD)
        env = self.env()
        self.assertEqual(env.base, GUARD)
        st = env.status()
        self.assertEqual((st["state"], st["reason"]), ("unavailable", "python"))
        with self.assertRaises(ae.EnvUnavailable) as cm:
            env.install()
        self.assertEqual(cm.exception.reason, "python")


class HelpersTest(Base):
    def test_base_python_order(self):
        engine_dir = os.path.join(self.tmp, "app", "engine")
        os.makedirs(engine_dir)
        given = os.path.join(self.tmp, "missing", "python3")
        self.assertEqual(ae.base_python({"KLASS_AGENTDOJO_PYTHON": given}, engine_dir), given)  # as given (P1)
        self.assertEqual(ae.base_python({}, engine_dir), sys.executable)
        arch = {"arm64": "arm64", "x86_64": "x64"}[platform.machine()]
        staged = os.path.join(self.tmp, "app", ".stage", "python", arch, "bin", "python3")
        os.makedirs(os.path.dirname(staged))
        with open(staged, "w") as f:
            f.write("")
        self.assertEqual(ae.base_python({}, engine_dir), staged)
        self.assertEqual(ae.base_python({"KLASS_AGENTDOJO_PYTHON": given}, engine_dir), given)

    def test_child_env_keeps_only_the_listed_names(self):
        environ = {"PATH": "/usr/bin", "HOME": "/var/empty/home-x", "LANG": "ko_KR.UTF-8", "TMPDIR": "/tmp/x",
                   "http_proxy": "http://127.0.0.1:9", "NO_PROXY": "localhost", "ALL_PROXY": "socks5://127.0.0.1:9",
                   "KLASS_ENGINE_TOKEN": "t", "OPENAI_API_KEY": "k", "PYTHONPATH": "/p", "PYTHONHOME": "/h",
                   "PIP_INDEX_URL": "http://127.0.0.1:9/simple"}
        with mock.patch.dict(os.environ, environ, clear=True):
            self.assertEqual(ae.child_env(), {"PATH": "/usr/bin", "HOME": "/var/empty/home-x", "LANG": "ko_KR.UTF-8",
                                              "TMPDIR": "/tmp/x", "http_proxy": "http://127.0.0.1:9",
                                              "NO_PROXY": "localhost", "ALL_PROXY": "socks5://127.0.0.1:9",
                                              "PYTHONNOUSERSITE": "1"})
            with_key = ae.child_env({"KLASS_AGENTDOJO_KEY": "fake-agentdojo-key-0001"})
        self.assertEqual(with_key["KLASS_AGENTDOJO_KEY"], "fake-agentdojo-key-0001")
        self.assertNotIn("KLASS_ENGINE_TOKEN", with_key)

    def test_lock_info_reads_the_header(self):
        info = ae.lock_info()
        with open(ae.LOCK_PATH, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        self.assertEqual(info, {"platforms": ["macosx_13_0_arm64", "macosx_13_0_x86_64"], "requirements": 70,
                                "sha256": digest, "download_bytes": {"arm64": 36286381, "x86_64": 36555180},
                                "installed_bytes": 232857600})
        lock = os.path.join(self.tmp, "unknown.lock")
        with open(lock, "w", encoding="utf-8") as f:
            f.write("# installed-bytes: unknown\nagentdojo==0.1.35 \\\n    --hash=sha256:00\n")
        self.assertEqual((ae.lock_info(lock)["installed_bytes"], ae.lock_info(lock)["requirements"]), (None, 1))

    def test_size_is_disk_usage_like_du(self):
        """Ruling R5: the size is disk blocks, the measure of du and of the lock's installed-bytes."""
        tree = os.path.join(self.tmp, "tree")
        sub = os.path.join(tree, "sub")
        os.makedirs(sub)
        small, sparse, big = (os.path.join(sub, "one-byte"), os.path.join(tree, "sparse"), os.path.join(tree, "big"))
        with open(small, "wb") as f:
            f.write(b"x")
        with open(sparse, "wb") as f:
            f.truncate(64 * 1024 * 1024)  # 64 MB long, no data written: almost no blocks
        with open(big, "wb") as f:
            f.write(b"y" * 1000000)
        os.link(big, os.path.join(tree, "big-hardlink"))  # the same inode: counted once
        os.symlink(big, os.path.join(tree, "big-symlink"))  # the link itself, never its target
        on_disk = [tree, sub, small, sparse, big, os.path.join(tree, "big-symlink")]
        size = ae._tree_size(tree)
        self.assertEqual(size, sum(os.lstat(p).st_blocks * 512 for p in on_disk))
        self.assertLess(size, 64 * 1024 * 1024)  # not the sparse file's st_size
        self.assertLess(size, 2 * 1000000)  # the hard-linked megabyte once
        du = subprocess.run(["du", "-sk", tree], capture_output=True, text=True, check=True)
        self.assertEqual(-(-size // 1024), int(du.stdout.split()[0]))

    def test_size_falls_back_to_bytes_without_st_blocks(self):
        tree = os.path.join(self.tmp, "tree")
        os.makedirs(tree)
        for name, data in (("a", b"abc"), ("b", b"x" * 10)):
            with open(os.path.join(tree, name), "wb") as f:
                f.write(data)
        real_lstat = os.lstat

        def without_blocks(path):
            st = real_lstat(path)
            return types.SimpleNamespace(st_size=st.st_size, st_mode=st.st_mode, st_nlink=st.st_nlink,
                                         st_dev=st.st_dev, st_ino=st.st_ino)

        with mock.patch.object(ae.os, "lstat", without_blocks):
            size = ae._tree_size(tree)
        self.assertEqual(size, real_lstat(tree).st_size + 3 + 10)

    def test_planned_and_constants(self):
        self.assertEqual({s: ae.planned(s) for s in ae.SUITES},
                         {"workspace": 600, "travel": 160, "banking": 160, "slack": 126})
        self.assertEqual(sum(ae.planned(s) for s in ae.SUITES), 1046)
        self.assertEqual((ae.VERSION, ae.BENCHMARK, ae.ATTACK, ae.STEPS),
                         ("0.1.35", "v1.2.2", "important_instructions", ("venv", "pip", "check")))
        self.assertEqual(ae.RUNNER_PATH, os.path.join(os.path.dirname(ae.LOCK_PATH), "runner.py"))
        self.assertEqual(os.path.basename(os.path.dirname(ae.RUNNER_PATH)), "agentdojo_runner")


def setUpModule():
    agentdojo_platform.start()


def tearDownModule():
    agentdojo_platform.stop()


if __name__ == "__main__":
    unittest.main()
