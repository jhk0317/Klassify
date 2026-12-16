import json
import os
import stat
import sys
import tempfile
import unittest
from unittest import mock

from klass_app import sandbox_docker as sd
from tests import fake_docker

GIB = 1024 ** 3
FAKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_docker.py")


class FakeDockerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def docker(self, **state):
        return fake_docker.install(self.tmp.name, state)

    def test_install_makes_an_executable_docker_that_which_finds(self):
        path = self.docker()
        self.assertTrue(os.stat(path).st_mode & stat.S_IXUSR)
        self.assertEqual(sd.find_docker({"PATH": self.tmp.name}, packaged=True), path)

    def test_ready(self):
        d = sd.detect(self.docker())
        self.assertEqual(d["state"], "ready")
        self.assertEqual((d["os"], d["arch"], d["mem_bytes"], d["cpus"]), ("linux", "arm64", 2055491584, 2))
        self.assertTrue(d["version"])
        self.assertEqual(d["error"], "")

    def test_missing(self):
        self.assertEqual(sd.detect(None)["state"], "missing")
        self.assertEqual(sd.detect(os.path.join(self.tmp.name, "nope"))["state"], "missing")

    def test_stopped_when_daemon_down(self):
        d = sd.detect(self.docker(down=True))
        self.assertEqual(d["state"], "stopped")
        self.assertIn("Cannot connect to the Docker daemon", d["error"])

    def test_stopped_error_is_capped(self):
        class P:
            returncode, stdout, stderr = 1, "", "x" * 1000
        d = sd.detect("/x/docker", run=lambda *a, **k: P())
        self.assertEqual((d["state"], len(d["error"])), ("stopped", 300))

    def test_stopped_on_timeout_and_permission(self):
        import subprocess

        def slow(*a, **k):
            raise subprocess.TimeoutExpired("docker", 10)

        def denied(*a, **k):
            raise PermissionError("nope")
        self.assertEqual(sd.detect("/x/docker", run=slow)["state"], "stopped")
        self.assertEqual(sd.detect("/x/docker", run=denied)["state"], "stopped")

    def test_unsupported_when_not_linux(self):
        server = dict(fake_docker.DEFAULTS["server"], Os="windows")
        d = sd.detect(self.docker(server=server))
        self.assertEqual((d["state"], d["os"]), ("unsupported", "windows"))

    def test_detect_passes_path_and_a_ten_second_timeout_and_no_secrets(self):
        seen = []

        class P:
            returncode, stdout, stderr = 0, json.dumps({"Os": "linux"}), ""

        def run(argv, **kw):
            seen.append((argv, kw))
            return P()
        sd.detect("/x/docker", run=run)
        for argv, kw in seen:
            self.assertEqual(kw["timeout"], 10)
            self.assertIn("PATH", kw["env"])
            self.assertEqual(argv[0], "/x/docker")
        self.assertEqual([a[0][1] for a in seen], ["version", "info"])

    def test_fake_runs_directly_and_records_calls(self):
        import subprocess
        calls = os.path.join(self.tmp.name, "calls.jsonl")
        self.docker(calls_file=calls)
        env = dict(os.environ, FAKE_DOCKER_STATE=os.path.join(self.tmp.name, "state.json"))
        p = subprocess.run([sys.executable, FAKE, "run", "img"], capture_output=True, text=True, env=env)
        self.assertLess(p.stdout.index("BEGIN PRIVATE KEY"), p.stdout.index("BEGIN CERTIFICATE"))
        p = subprocess.run([sys.executable, FAKE, "build", "-t", "a:1", "."], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0)
        p = subprocess.run([sys.executable, FAKE, "image", "inspect", "-f", "{{.Id}}", "a:1"], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0)
        p = subprocess.run([sys.executable, FAKE, "image", "inspect", "-f", "{{.Id}}", "b:1"], capture_output=True, text=True, env=env)
        self.assertNotEqual(p.returncode, 0)
        with open(calls) as f:
            self.assertEqual(json.loads(f.readline()), ["run", "img"])


class DockerEnvTest(unittest.TestCase):
    def test_only_what_picks_and_reaches_the_daemon(self):
        """PATH, HOME, the DOCKER_* that pick the daemon, and what an ssh:// context (SSH_AUTH_SOCK) or a TLS
        DOCKER_HOST (DOCKER_CERT_PATH, DOCKER_TLS_VERIFY) needs to reach it. Nothing else of the engine's."""
        env = {"PATH": "/bin", "HOME": "/h", "DOCKER_HOST": "tcp://box:2376", "DOCKER_CONTEXT": "c", "DOCKER_CONFIG": "/cfg",
               "SSH_AUTH_SOCK": "/tmp/agent.sock", "DOCKER_CERT_PATH": "/certs", "DOCKER_TLS_VERIFY": "1",
               "KLASS_ENGINE_TOKEN": "t", "OPENROUTER_KEY": "k", "SSH_AGENT_PID": "1"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(sd.docker_env(), {k: env[k] for k in (
                "PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "SSH_AUTH_SOCK", "DOCKER_CERT_PATH",
                "DOCKER_TLS_VERIFY")})
        with mock.patch.dict(os.environ, {"PATH": "/bin"}, clear=True):
            self.assertEqual(sd.docker_env(), {"PATH": "/bin"})  # unset ones are left out


class FindDockerTest(unittest.TestCase):
    def test_klass_docker_honoured_unpackaged_ignored_packaged(self):
        with tempfile.TemporaryDirectory() as t:
            path = fake_docker.install(t, {})
            self.assertEqual(sd.find_docker({"KLASS_DOCKER": path, "PATH": ""}, packaged=False), path)
            self.assertNotEqual(sd.find_docker({"KLASS_DOCKER": path, "PATH": ""}, packaged=True), path)


class MaxSessionsTest(unittest.TestCase):
    def test_formula(self):
        self.assertEqual(sd.max_sessions(2055491584), 2)
        self.assertEqual(sd.max_sessions(6 * GIB), 5)
        self.assertEqual(sd.max_sessions(32 * GIB), 5)
        self.assertEqual(sd.max_sessions(None), 2)


class DetectorTest(unittest.TestCase):
    def test_caches_within_ttl_and_reruns_after(self):
        n = []

        class P:
            returncode, stdout, stderr = 0, json.dumps({"Os": "linux"}), ""

        def run(argv, **kw):
            n.append(argv[1])
            return P()
        now = [0.0]
        det = sd.Detector("/x/docker", ttl=10.0, clock=lambda: now[0], run=run)
        det.get()
        det.get()
        self.assertEqual(n.count("version"), 1)
        now[0] = 5
        det.get()
        self.assertEqual(n.count("version"), 1)
        now[0] = 11
        det.get()
        self.assertEqual(n.count("version"), 2)
        det.get(fresh=True)
        self.assertEqual(n.count("version"), 3)



class DetectorThreadsTest(unittest.TestCase):
    def test_concurrent_cold_get_runs_docker_once_and_never_raises(self):
        import threading
        import time
        n, errors = [], []

        class P:
            returncode, stdout, stderr = 0, json.dumps({"Os": "linux"}), ""

        def run(argv, **kw):
            n.append(argv[1])
            time.sleep(0.05)
            return P()
        det = sd.Detector("/x/docker", run=run)

        def go():
            try:
                det.get()
            except Exception as e:  # noqa
                errors.append(e)
        ts = [threading.Thread(target=go) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(n.count("version"), 1)

    def test_slow_detect_does_not_make_waiters_rerun_it(self):
        import threading
        n = []
        now = [0.0]

        class P:
            returncode, stdout, stderr = 0, json.dumps({"Os": "linux"}), ""

        def run(argv, **kw):
            n.append(argv[1])
            now[0] += 30  # slower than the ttl
            return P()
        det = sd.Detector("/x/docker", ttl=10.0, clock=lambda: now[0], run=run)
        ts = [threading.Thread(target=det.get) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(n.count("version"), 1)

    def test_oserror_is_stopped(self):
        def boom(*a, **k):
            raise OSError("Exec format error")
        self.assertEqual(sd.detect("/x/docker", run=boom)["state"], "stopped")


class FakeDockerConcurrencyAndFormatsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state.json")

    def go(self, *args, **kw):
        import subprocess
        env = dict(os.environ, FAKE_DOCKER_STATE=self.state)
        return subprocess.run([sys.executable, FAKE] + list(args), capture_output=True, text=True, env=env, **kw)

    def test_parallel_builds_keep_every_image_and_calls_stay_whole_lines(self):
        import subprocess
        calls = os.path.join(self.tmp.name, "calls.jsonl")
        fake_docker.install(self.tmp.name, {"calls_file": calls, "build_seconds": 0.2})
        env = dict(os.environ, FAKE_DOCKER_STATE=self.state)
        procs = [subprocess.Popen([sys.executable, FAKE, "build", "-t", "img%d:1" % i, "."], stdout=subprocess.DEVNULL, env=env)
                 for i in range(8)]
        reads = [self.go("image", "ls", "--format", "{{.Repository}}:{{.Tag}}") for _ in range(10)]
        for p in procs:
            self.assertEqual(p.wait(), 0)
        for r in reads:
            self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.state) as f:
            self.assertEqual(len(json.load(f)["images"]), 8)
        with open(calls) as f:
            lines = f.read().splitlines()
        self.assertEqual(len(lines), 18)
        for l in lines:
            json.loads(l)

    def test_formats_and_filters(self):
        fake_docker.install(self.tmp.name, {
            "images": {"klassify-sandbox:p5b": "sha256:abc"},
            "image_meta": {"klassify-sandbox:p5b": {"Labels": {"klassify.sandbox": "1"}}},
            "containers": [{"id": "c1", "name": "klassify-fakenet-x", "labels": {"klass.sandbox": "1"}},
                           {"id": "c2", "name": "other", "labels": {}}],
            "networks": [{"name": "klassify-run-x", "labels": {"klass.sandbox": "1"}}, {"name": "bridge", "labels": {}}]})
        self.assertEqual(self.go("ps", "-a", "--filter", "label=klass.sandbox=1", "--format", "{{.ID}}").stdout, "c1\n")
        self.assertEqual(self.go("ps", "--format", "{{.Names}}").stdout, "klassify-fakenet-x\nother\n")
        self.assertEqual(self.go("network", "ls", "--filter", "label=klass.sandbox=1", "--format", "{{.Name}}").stdout, "klassify-run-x\n")
        self.assertEqual(self.go("image", "ls", "--filter", "label=klassify.sandbox=1", "--format", "{{.Repository}}:{{.Tag}}").stdout, "klassify-sandbox:p5b\n")
        self.assertEqual(self.go("image", "ls", "--format", "{{.ID}}").stdout, "sha256:abc\n")
        self.assertEqual(self.go("image", "inspect", "-f", "{{.Id}}", "klassify-sandbox:p5b").stdout, "sha256:abc\n")
        self.assertEqual(json.loads(self.go("image", "inspect", "-f", "{{json .Config.Labels}}", "klassify-sandbox:p5b").stdout), {"klassify.sandbox": "1"})
        self.assertEqual(self.go("image", "inspect", "-f", "{{.Size}}", "klassify-sandbox:p5b").returncode, 0)
        self.assertEqual(self.go("image", "inspect", "-f", "{{.Created}}", "klassify-sandbox:p5b").returncode, 0)
        r = self.go("ps", "--format", "{{.Status}}")
        self.assertEqual(r.returncode, 2)
        self.assertIn("unsupported --format", r.stderr)
        self.assertEqual(self.go("image", "inspect", "-f", "{{.Id}}", "nope").returncode, 1)

    def test_quiet_prints_ids_only(self):
        """The executor's cleanup reads `ps -aq` and `network ls -q` and removes what they print."""
        fake_docker.install(self.tmp.name, {
            "images": {"klassify-sandbox:p5b": "sha256:abc"},
            "image_meta": {"klassify-sandbox:p5b": {"Labels": {"klassify.sandbox": "1"}}},
            "containers": [{"id": "c1", "name": "n1", "labels": {"klass.sandbox": "1", "klass.sandbox.owner": "a"}},
                           {"id": "c2", "name": "n2", "labels": {"klass.sandbox": "1", "klass.sandbox.owner": "b"}}],
            "networks": [{"name": "klassify-run-x", "labels": {"klass.sandbox": "1", "klass.sandbox.owner": "a"}},
                         {"name": "klassify-run-y", "id": "n-y", "labels": {"klass.sandbox": "1", "klass.sandbox.owner": "b"}}]})
        owner_a = ["--filter", "label=klass.sandbox=1", "--filter", "label=klass.sandbox.owner=a"]
        self.assertEqual(self.go("ps", "-aq", *owner_a).stdout, "c1\n")
        self.assertEqual(self.go("ps", "-qa").stdout, "c1\nc2\n")
        self.assertEqual(self.go("ps", "-a", "--quiet").stdout, "c1\nc2\n")
        self.assertEqual(self.go("ps", "-q", "--filter", "label=klass.sandbox.owner=nobody").stdout, "")
        self.assertEqual(self.go("network", "ls", "-q", *owner_a).stdout, "net-klassify-run-x\n")
        self.assertEqual(self.go("network", "ls", "--quiet").stdout, "net-klassify-run-x\nn-y\n")
        self.assertEqual(self.go("image", "ls", "-q", "--filter", "label=klassify.sandbox=1").stdout, "sha256:abc\n")
        # what cleanup then does with the ids
        self.assertEqual(self.go("network", "rm", "net-klassify-run-x").returncode, 0)
        self.assertEqual(self.go("rm", "-f", "c1").returncode, 0)
        with open(self.state) as f:
            st = json.load(f)
        self.assertEqual([c["id"] for c in st["containers"]], ["c2"])
        self.assertEqual([n["name"] for n in st["networks"]], ["klassify-run-y"])

    def test_build_exit_falls_back_to_the_empty_tag(self):
        """The e2e fake fails every build without knowing the tag the engine will ask for."""
        fake_docker.install(self.tmp.name, {"build_exit": {"": 1, "ok:1": 0}, "build_log": "dial tcp: lookup x: no such host\n"})
        r = self.go("build", "-t", "klassify-fakenet:abc", ".")
        self.assertEqual((r.returncode, r.stdout), (1, "dial tcp: lookup x: no such host\n"))
        self.assertEqual(self.go("build", "-t", "ok:1", ".").returncode, 0)
        with open(self.state) as f:
            self.assertEqual(list(json.load(f)["images"]), ["ok:1"])

    def test_edit_changes_the_state_under_the_lock(self):
        fake_docker.install(self.tmp.name, {"containers": []})
        fake_docker.edit(self.state, lambda st: st["containers"].append({"id": "c9", "name": "n9", "labels": {}}))
        self.assertEqual(self.go("ps", "-q").stdout, "c9\n")


if __name__ == "__main__":
    unittest.main()
