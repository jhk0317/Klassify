"""The sandbox manager, the executor process and the /v1/sandbox routes, on the fake docker (KLASS_DOCKER) with the
real vendored executor. No real Docker is used."""
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from bench.sandbox import SandboxClient
from klass_app import sandbox_images as si
from klass_app import seed
from tests import fake_docker

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE_HASH = seed.sandbox_source_hash()
TAG = SOURCE_HASH[:12]
FP = hashlib.sha256(fake_docker.PEM_CERT.encode()).hexdigest()[:16]  # the fake's CA, as ready_images and a prepare write it
NAMES = si.image_names(TAG, FP)
TOOLS = ["exec_container", "run_macro", "run_notebook_cell", "run_shell"]
ROUTE_KEYS = {"docker", "image", "executor", "runs_at_once", "owner"}


def owner_of(data_dir):
    return "klassify-" + hashlib.sha256(os.path.abspath(data_dir).encode("utf-8")).hexdigest()[:8]


def wait_for(pred, timeout=20.0, what="condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        time.sleep(0.05)
    raise AssertionError("timed out waiting for " + what)


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def labels(owner):
    return {"klass.sandbox": "1", "klass.sandbox.owner": owner}


class Hung:
    """A stand-in executor that runs; `answering` False makes its health time out, as a hung process's would. Each
    one made is in `Hung.made` (a test resets it)."""
    made = []

    def __init__(self, *args):
        self.url, self.secret, self.answering, self.stopped = "http://127.0.0.1:9", "s", True, False
        self.client = SandboxClient(self.url, self.secret)
        self.pid = self.returncode = None
        self.health_timeouts = []
        Hung.made.append(self)

    def start(self, timeout=30.0, keep_log=False):
        return self.health()

    def alive(self):
        return not self.stopped

    def health(self, timeout=15.0):
        self.health_timeouts.append(timeout)
        if not self.answering or self.stopped:
            return None
        return {"ok": True, "tools": TOOLS, "images": {n: "sha256:x" for n in NAMES.values()}}

    def stop(self, wait=10.0):
        self.stopped = True


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="klass-sbx-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.state_path = os.path.join(self.bin, "state.json")
        self.calls = os.path.join(self.tmp, "calls.jsonl")

    def docker(self, **state):
        """Install the fake and point KLASS_DOCKER at it for this test."""
        state.setdefault("calls_file", self.calls)
        path = fake_docker.install(self.bin, state)
        patch = mock.patch.dict(os.environ, {"KLASS_DOCKER": path})
        patch.start()
        self.addCleanup(patch.stop)
        self.docker_path = path
        return path

    def data(self, name="data"):
        d = os.path.join(self.tmp, name)
        os.makedirs(d, exist_ok=True)
        return d

    def edit(self, fn):
        fake_docker.edit(self.state_path, fn)

    def fake_state(self):
        with open(self.state_path) as f:
            return json.load(f)

    def argvs(self):
        if not os.path.exists(self.calls):
            return []
        with open(self.calls) as f:
            return [json.loads(l) for l in f if l.strip()]

    def ready_images(self, data_dir):
        """The fake's images as a finished prepare leaves them, bound to data_dir's CA (a fake key and cert)."""
        ca = os.path.join(data_dir, "sandbox", "ca")
        os.makedirs(ca, mode=0o700, exist_ok=True)
        with open(os.path.join(ca, "sandbox-ca.crt"), "w") as f:
            f.write(fake_docker.PEM_CERT)
        fd = os.open(os.path.join(ca, "sandbox-ca.key"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(fake_docker.PEM_KEY)
        fp = si.ca_fingerprint(os.path.join(ca, "sandbox-ca.crt"))

        def fn(st):
            for name in NAMES.values():
                st["images"][name] = "sha256:" + hashlib.sha256(name.encode()).hexdigest()
                st["image_meta"][name] = {"Created": "2026-12-17T01:02:03Z", "Size": 1000,
                                          "Labels": {"klassify.sandbox": "1", "klassify.sandbox.source": TAG,
                                                     "klassify.sandbox.ca": fp}}
        self.edit(fn)

    def manager(self, data_dir):
        """A manager that asks Docker at every tick (detect_ttl 0), so a test sees a change at its next tick()."""
        from klass_app.sandbox_manager import SandboxManager
        m = SandboxManager(SimpleNamespace(data_dir=data_dir), detect_ttl=0)
        self.addCleanup(m.stop)
        return m

    def kill_later(self, target):
        """No stray executor after a failed test: target is an Executor (our child) or the pid of a grandchild."""
        def kill():
            if isinstance(target, int):
                try:
                    os.kill(target, signal.SIGKILL)
                except OSError:
                    pass
            elif target.alive():
                target.proc.kill()
                target.proc.wait(5)
        self.addCleanup(kill)


class StatusTest(Base):
    def test_status_follows_docker_states(self):
        self.docker()
        d = self.data()
        m = self.manager(d)
        st = m.status()  # before the monitor's first pass: one detection, here
        self.assertEqual(set(st), ROUTE_KEYS)
        self.assertEqual(st["docker"], {"state": "ready", "version": "29.2.1", "arch": "arm64",
                                        "mem_bytes": 2055491584, "cpus": 2})
        self.assertEqual(set(st["image"]), {"state", "step", "steps", "step_name", "reason", "size_bytes", "built_at"})
        self.assertEqual(st["image"]["state"], "none")
        self.assertEqual(st["image"]["steps"], 5)
        self.assertIsNone(st["image"]["built_at"])
        self.assertEqual(st["executor"], {"state": "off", "reason": None})
        self.assertEqual(st["runs_at_once"], 1)  # 2 GiB: max_sessions 2, one kept free
        self.assertEqual(st["owner"], owner_of(d))
        self.assertEqual([a[0] for a in self.argvs()].count("version"), 1)

        # the route serves the snapshot: no docker call per request
        n = len(self.argvs())
        m.status()
        m.status()
        self.assertEqual(len(self.argvs()), n)

        self.edit(lambda s: s.update(down=True))
        self.assertEqual(m.status()["docker"]["state"], "ready")  # until the monitor looks again
        m.tick()
        st = m.status()
        self.assertEqual(st["docker"]["state"], "stopped")
        self.assertIsNone(st["docker"]["version"])
        self.assertFalse(m.ready())

        with mock.patch("klass_app.sandbox_docker.find_docker", return_value=None):
            m.tick()
        self.assertEqual(m.status()["docker"]["state"], "missing")

        self.edit(lambda s: s.update(down=False))
        m.tick()
        self.assertEqual(m.status()["docker"]["state"], "ready")

    def test_prepare_failure_shows_reason(self):
        # it fails at base, after the ca step: the images can be named, so their re-read asks docker
        self.docker(build_exit={NAMES["base"]: 1}, build_log="E: Temporary failure resolving 'ports.ubuntu.com'\n")
        m = self.manager(self.data())
        ended = []
        done = threading.Event()
        m.on_prepare_end(lambda snap: (ended.append(snap), done.set()))
        m.tick()
        m.prepare()
        self.assertTrue(done.wait(30))
        self.assertEqual([(e["state"], e["reason"]) for e in ended], [("failed", "network")])
        calls = self.argvs()
        build = max(i for i, c in enumerate(calls) if c[0] == "build")
        self.assertIn(["image", "inspect", "--format", "{{.Id}}", NAMES["fakenet"]], calls[build:])  # re-read at its end
        img = m.status()["image"]
        self.assertEqual((img["state"], img["reason"], img["step"], img["step_name"]), ("failed", "network", 3, "base"))
        self.assertEqual(m.status()["executor"]["state"], "off")
        self.assertFalse(m.ensure_running())  # no images: nothing to start

    def test_ensure_running_starts_in_the_background(self):
        self.docker()
        d = self.data()
        m = self.manager(d)
        self.assertFalse(m.ensure_running())  # Docker ready, images none
        self.assertEqual(m.status()["executor"]["state"], "off")

        self.ready_images(d)
        m2 = self.manager(d)
        readied = threading.Event()
        m2.on_ready(readied.set)
        self.assertTrue(m2.ensure_running())  # returns at once; the executor starts in its own thread
        self.assertTrue(readied.wait(30))
        self.kill_later(m2.executor)
        self.assertTrue(m2.ready())
        self.assertTrue(m2.ensure_running())
        self.edit(lambda s: s.update(down=True))
        m2.tick()
        m3 = self.manager(self.data("other"))
        self.assertFalse(m3.ensure_running())  # Docker not ready


class ExecutorTest(Base):
    def test_prepare_then_executor_ready(self):
        self.docker()
        d = self.data()
        m = self.manager(d)
        ended, readied = [], threading.Event()
        m.on_prepare_end(ended.append)
        m.on_ready(readied.set)
        m.tick()
        self.assertEqual(m.status()["image"]["state"], "none")
        self.assertFalse(m.ready())
        self.assertIsNone(m.record())
        off = m.client()
        self.assertIsInstance(off, SandboxClient)
        self.assertEqual((off.url, off.secret), ("http://127.0.0.1:9", ""))
        self.assertFalse(off.health(fresh=True)["ok"])

        st = m.prepare()
        self.assertEqual(st["image"]["state"], "building")
        self.assertTrue(readied.wait(60), "the executor never became ready")
        self.assertEqual([e["state"] for e in ended], ["done"])
        self.kill_later(m.executor)
        self.assertTrue(m.ready())

        st = m.status()
        self.assertEqual(st["image"]["state"], "ready")
        self.assertEqual(st["image"]["step"], 5)
        self.assertEqual(st["image"]["size_bytes"], 2000000)  # office + fakenet, the fake's default sizes
        self.assertEqual(st["image"]["built_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(st["executor"], {"state": "ready", "reason": None})

        h = m.executor.health()
        self.assertEqual(sorted(h["tools"]), TOOLS)
        self.assertEqual(h["max_sessions"], 2)
        self.assertEqual(set(h["images"]), {NAMES["sandbox"], NAMES["office"], NAMES["fakenet"]})
        self.assertTrue(all(h["images"].values()))
        c = m.client()
        self.assertIsInstance(c, SandboxClient)
        self.assertEqual((c.url, c.secret), (m.executor.url, m.executor.secret))
        self.assertTrue(c.health(fresh=True)["ok"])

        rec = m.record()
        self.assertEqual(rec, {"runtime": "runc", "docker_version": "29.2.1", "os": "linux", "arch": "arm64",
                               "isolation": "per-run", "images": self.fake_state()["images"],
                               "source_hash": SOURCE_HASH})
        self.assertEqual(set(rec["images"]), set(NAMES.values()))

        # nothing is building: DELETE neither cancels nor waits
        with mock.patch.object(m._prep, "cancel") as cancel, mock.patch.object(m._prep, "join") as join:
            self.assertEqual(m.cancel_prepare()["image"]["state"], "ready")
        cancel.assert_not_called()
        join.assert_not_called()

    def test_executor_env_holds_no_key(self):
        from klass_app import sandbox_exec
        self.docker()
        d = self.data()
        self.ready_images(d)
        m = self.manager(d)
        with mock.patch.dict(os.environ, {"KLASS_ENGINE_TOKEN": "engine-token-xyz"}), \
                mock.patch.object(sandbox_exec.subprocess, "Popen", wraps=subprocess.Popen) as popen:
            m.tick()
        self.assertTrue(m.ready())
        ex = m.executor
        self.kill_later(ex)
        spawns = [c for c in popen.call_args_list if "sandbox.executor" in c[0][0]]
        self.assertEqual(len(spawns), 1)
        argv, kw = spawns[0][0][0], spawns[0][1]
        port = argv[7]
        self.assertEqual(argv, [sys.executable, "-B", "-m", "sandbox.executor", "--host", "127.0.0.1", "--port", port,
                                "--watch-stdin"])
        self.assertEqual(ex.url, "http://127.0.0.1:" + port)
        self.assertEqual(kw["cwd"], ENGINE)
        self.assertEqual(kw["stdin"], subprocess.PIPE)
        env = kw["env"]
        sb = os.path.join(d, "sandbox")
        want = {"PYTHONPATH": ENGINE, "PYTHONNOUSERSITE": "1", "SANDBOX_SECRET": ex.secret, "SANDBOX_ISOLATION": "per-run",
                "SANDBOX_OWNER": owner_of(d), "SANDBOX_DOCKER": self.docker_path, "SANDBOX_MAX_SESSIONS": "2",
                "SANDBOX_IMAGE": NAMES["sandbox"], "SANDBOX_OFFICE_IMAGE": NAMES["office"],
                "FAKENET_IMAGE": NAMES["fakenet"], "FAKENET_CA_DIR": os.path.join(sb, "ca"),
                "FAKENET_STATE": os.path.join(sb, "state"), "FAKENET_RESOLV_MOUNT": "0", "SANDBOX_CLEANUP": "1"}
        self.assertEqual({k: env.get(k) for k in want}, want)
        self.assertGreaterEqual(len(ex.secret), 40)
        self.assertNotIn("KLASS_ENGINE_TOKEN", env)
        for k, v in env.items():
            self.assertNotIn("BEGIN", v, k)
            self.assertNotIn("PRIVATE KEY", v, k)

        seen = subprocess.run(["ps", "-o", "command=", "-p", str(ex.pid)], capture_output=True, text=True).stdout
        self.assertIn("sandbox.executor", seen)
        self.assertNotIn("BEGIN", seen)
        self.assertNotIn(ex.secret, seen)
        for a in argv:
            self.assertNotIn("BEGIN", a)
            self.assertNotIn(ex.secret, a)

        log = os.path.join(sb, "executor.log")
        with open(log) as f:
            text = f.read()
        self.assertIn("sandbox executor on", text)  # its stdout goes to the log
        self.assertNotIn("BEGIN", text)
        self.assertNotIn("PRIVATE KEY", text)
        self.assertNotIn(ex.secret, text)
        self.assertEqual(os.stat(log).st_mode & 0o777, 0o600)

    def test_engine_death_stops_executor(self):
        old = {"id": "c-old", "name": "klassify-fakenet-old", "labels": None}
        other = {"id": "c-other", "name": "klassify-fakenet-other", "labels": labels("klassify-00000000")}
        d = self.data()
        owner = owner_of(d)
        old["labels"] = labels(owner)
        docker = self.docker(containers=[old, other])
        self.ready_images(d)
        code = (
            "import json, os, sys\n"
            "from klass_app.sandbox_exec import Executor\n"
            "from klass_app.sandbox_images import names_for\n"
            "ex = Executor(sys.executable, sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], 2, names_for(sys.argv[2], sys.argv[5]))\n"
            "ex.start()\n"
            "print(json.dumps({'pid': ex.pid}), flush=True)\n"
            "sys.stdin.readline()\n"
            "os._exit(0)\n")
        parent = subprocess.Popen([sys.executable, "-c", code, ENGINE, d, docker, owner, TAG], cwd=ENGINE,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(parent.kill)
        self.addCleanup(parent.stdout.close)
        self.addCleanup(parent.stdin.close)
        line = parent.stdout.readline()
        pid = json.loads(line)["pid"]
        self.kill_later(pid)
        self.assertFalse(gone(pid))
        self.assertIn(["rm", "-f", "c-old"], self.argvs())  # its own leftovers go when it starts

        # a container of a run in flight when the engine dies
        self.edit(lambda st: st["containers"].append({"id": "c-live", "name": "klassify-fakenet-live",
                                                      "labels": labels(owner)}))
        n = len(self.argvs())
        parent.stdin.write("\n")
        parent.stdin.flush()
        self.assertEqual(parent.wait(10), 0)
        wait_for(lambda: gone(pid), 10, "the executor to exit after its engine died")
        calls = self.argvs()[n:]
        self.assertIn(["ps", "-aq", "--filter", "label=klass.sandbox=1", "--filter", "label=klass.sandbox.owner=" + owner],
                      calls)
        self.assertIn(["rm", "-f", "c-live"], calls)
        self.assertEqual([c["id"] for c in self.fake_state()["containers"]], ["c-other"])

    def test_two_owners_do_not_touch_each_other(self):
        self.docker()
        a, b = self.data("a"), self.data("b")
        self.ready_images(a)
        self.ready_images(b)  # the same fake CA, so the same images are ready for both
        ma, mb = self.manager(a), self.manager(b)
        oa, ob = owner_of(a), owner_of(b)
        self.assertNotEqual(oa, ob)
        self.assertEqual((ma.owner, mb.owner), (oa, ob))
        ma.tick()
        self.assertTrue(ma.ready())
        self.kill_later(ma.executor)

        def seed_objects(st):
            st["containers"] += [{"id": "a-live", "name": "klassify-fakenet-a", "labels": labels(oa)},
                                 {"id": "b-old", "name": "klassify-fakenet-b", "labels": labels(ob)}]
            st["networks"] += [{"name": "klassify-run-a", "labels": labels(oa)},
                               {"name": "klassify-run-b", "labels": labels(ob)}]
        self.edit(seed_objects)
        n = len(self.argvs())
        mb.tick()
        self.assertTrue(mb.ready())
        self.kill_later(mb.executor)
        calls = self.argvs()[n:]
        listing = [c for c in calls if c[0] == "ps" or c[:2] == ["network", "ls"]]
        self.assertEqual(len(listing), 2)
        for c in listing:
            self.assertIn("label=klass.sandbox.owner=" + ob, c)
        for c in calls:
            self.assertNotIn("label=klass.sandbox.owner=" + oa, c)
        self.assertIn(["rm", "-f", "b-old"], calls)
        self.assertIn(["network", "rm", "net-klassify-run-b"], calls)
        st = self.fake_state()
        self.assertEqual([c["id"] for c in st["containers"]], ["a-live"])
        self.assertEqual([n["name"] for n in st["networks"]], ["klassify-run-a"])
        self.assertTrue(ma.executor.health()["ok"])

    def test_restart_once_then_failed(self):
        self.docker()
        d = self.data()
        self.ready_images(d)
        m = self.manager(d)
        readies, losts = [], []
        m.on_ready(lambda: readies.append(1))
        m.on_lost(lambda: losts.append(1))
        m.tick()
        self.assertTrue(m.ready())
        first = m.executor
        self.kill_later(first)
        os.kill(first.pid, signal.SIGKILL)
        wait_for(lambda: not first.alive(), 10, "the first executor to die")
        m.tick()  # restarted once
        self.assertTrue(m.ready())
        second = m.executor
        self.kill_later(second)
        self.assertNotEqual(second.pid, first.pid)
        self.assertNotEqual(second.secret, first.secret)
        self.assertEqual((len(readies), losts), (2, []))

        os.kill(second.pid, signal.SIGKILL)
        wait_for(lambda: not second.alive(), 10, "the second executor to die")
        m.tick()
        st = m.status()["executor"]
        self.assertEqual(st["state"], "failed")
        self.assertTrue(st["reason"])
        self.assertFalse(m.ready())
        self.assertIsNone(m.executor)
        self.assertEqual(m.client().url, "http://127.0.0.1:9")
        self.assertFalse(m.ensure_running())
        m.tick()  # no third start; the second failed check in a row is the lost sandbox
        self.assertEqual(m.status()["executor"]["state"], "failed")
        self.assertEqual(len(losts), 1)
        spawns = [c for c in self.argvs() if c[:2] == ["ps", "-aq"]]
        self.assertEqual(len(spawns), 2)  # each executor's start-up cleanup: two starts in all

        # Docker going away and coming back gives the executor its allowance again
        self.edit(lambda s: s.update(down=True))
        m.tick()
        self.edit(lambda s: s.update(down=False))
        m.tick()
        self.assertTrue(m.ready())
        self.kill_later(m.executor)
        self.assertEqual(len(readies), 3)

    def test_lost_fires_once_and_rearms(self):
        self.docker()
        d = self.data()
        self.ready_images(d)
        m = self.manager(d)
        readies, losts = [], []
        m.on_lost(lambda: 1 / 0)  # a failing callback is logged, never fatal
        m.on_lost(lambda: losts.append(1))
        m.on_ready(lambda: readies.append(1))
        m.tick()
        self.assertTrue(m.ready())
        ex = m.executor
        self.kill_later(ex)
        self.assertEqual(readies, [1])

        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.edit(lambda s: s.update(down=True))
            m.tick()
            self.assertEqual(losts, [])  # one failed check
            m.tick()
            self.assertEqual(losts, [1])
            m.tick()
            self.assertEqual(losts, [1])  # once
        self.assertIn("ZeroDivisionError", err.getvalue())
        self.assertFalse(m.ready())
        self.assertIs(m.executor, ex)  # kept: Docker may come back
        self.assertTrue(ex.alive())

        self.edit(lambda s: s.update(down=False))
        m.tick()
        self.assertTrue(m.ready())
        self.assertEqual(readies, [1, 1])
        with mock.patch("sys.stderr", io.StringIO()):
            self.edit(lambda s: s.update(down=True))
            m.tick()
            m.tick()
        self.assertEqual(losts, [1, 1])  # armed again by on_ready

    def test_monitor_thread_starts_and_restarts(self):
        from klass_app.sandbox_manager import SandboxManager
        self.docker()
        d = self.data()
        self.ready_images(d)
        m = SandboxManager(SimpleNamespace(data_dir=d), interval=0.2)
        self.addCleanup(m.stop)
        readies = []
        m.on_ready(lambda: readies.append(1))
        m.start()
        m.start()  # a no-op
        wait_for(m.ready, 30, "the monitor to start the executor")
        first = m.executor
        self.kill_later(first)
        first.proc.kill()
        wait_for(lambda: len(readies) == 2, 30, "the restart")
        self.assertTrue(m.ready())
        self.assertIsNot(m.executor, first)
        self.kill_later(m.executor)
        last = m.executor
        m.stop()
        self.assertFalse(last.alive())
        self.assertFalse(m._thread.is_alive())

    def test_a_proxy_does_not_come_between_engine_and_executor(self):
        """HTTP_PROXY (or a macOS system proxy) at a dead port: ready() and the client the runs get both work, on the
        same transport, and the secret never goes to the proxy."""
        import socket
        import urllib.request
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            dead = s.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if k.lower() not in ("no_proxy", "http_proxy", "https_proxy", "all_proxy")}
        env.update(HTTP_PROXY="http://127.0.0.1:%d" % dead, http_proxy="http://127.0.0.1:%d" % dead)
        for p in (mock.patch.dict(os.environ, env, clear=True), mock.patch.object(urllib.request, "_opener", None)):
            p.start()
            self.addCleanup(p.stop)
        self.docker()
        d = self.data()
        self.ready_images(d)
        m = self.manager(d)
        m.tick()
        self.assertTrue(m.ready())
        self.kill_later(m.executor)
        c = m.client()
        h = c.health(fresh=True)
        self.assertTrue(h["ok"], h)
        self.assertEqual(sorted(h["tools"]), TOOLS)
        self.assertTrue(m.executor.health()["ok"])

    def test_executor_that_stops_answering_is_restarted_once_then_failed(self):
        from klass_app import sandbox_manager

        Hung.made = []
        self.docker()
        d = self.data()
        self.ready_images(d)
        with mock.patch.object(sandbox_manager, "Executor", Hung):
            m = sandbox_manager.SandboxManager(SimpleNamespace(data_dir=d), health_timeout=0.5, detect_ttl=0)
            self.addCleanup(m.stop)
            readies, losts, fails = [], [], []
            m.on_ready(lambda: readies.append(1))
            m.on_lost(lambda: losts.append(1))
            m.on_failed(fails.append)
            m.tick()
            self.assertTrue(m.ready())
            first = Hung.made[0]
            self.assertIs(m.client(), first.client)

            # Docker away: the executor is not asked, so it is not restarted (the lost sandbox is told as usual)
            self.edit(lambda s: s.update(down=True))
            m.tick()
            m.tick()
            m.tick()
            self.edit(lambda s: s.update(down=False))
            m.tick()
            self.assertEqual((len(Hung.made), first.stopped, len(readies), len(losts)), (1, False, 2, 1))
            self.assertEqual(fails, ["docker stopped"])  # Docker going away is told too: a held batch stops waiting

            first.answering = False
            m.tick()
            self.assertEqual(m.status()["executor"]["state"], "starting")  # one check without an answer
            self.assertFalse(first.stopped)
            m.tick()  # the second: stopped, restarted
            self.assertTrue(first.stopped)
            self.assertEqual(len(Hung.made), 2)
            self.assertTrue(m.ready())
            self.assertEqual(m.status()["executor"], {"state": "ready", "reason": None})
            self.assertEqual((len(readies), len(losts)), (3, 2))
            self.assertIn(0.5, first.health_timeouts)

            second = Hung.made[1]
            second.answering = False
            m.tick()
            m.tick()
            self.assertTrue(second.stopped)
            st = m.status()["executor"]
            self.assertEqual(st, {"state": "failed", "reason": "the executor stopped answering"})
            self.assertEqual(fails, ["docker stopped", "the executor stopped answering"])  # once, at the second death
            m.tick()
            self.assertEqual(len(Hung.made), 2)  # no third start
            self.assertEqual(len(losts), 3)  # each silence: two failed checks in a row while armed
            self.assertEqual(len(fails), 2)

    def test_the_runs_client_is_one_object_per_executor(self):
        """The batch runner tells executors apart by their client's identity (bench/batch.py refresh_sandbox and
        sandbox_state): the same object while one executor runs, and while none does; a new one after a restart."""
        from klass_app import runner, sandbox_manager
        Hung.made = []
        self.docker()
        d = self.data()
        self.ready_images(d)
        with mock.patch.object(sandbox_manager, "Executor", Hung):
            m = sandbox_manager.SandboxManager(SimpleNamespace(data_dir=d), health_timeout=0.5)
            self.addCleanup(m.stop)
            jobs = runner.AppJobs(SimpleNamespace(sandbox=m))
            off = jobs.sandbox
            self.assertIs(jobs.sandbox, off)  # no executor
            self.assertEqual(off.url, "http://127.0.0.1:9")
            m.tick()
            self.assertTrue(m.ready())
            live = jobs.sandbox
            self.assertIs(live, Hung.made[0].client)
            self.assertIs(jobs.sandbox, live)
            Hung.made[0].stop()  # it died
            m.tick()  # restarted
            self.assertTrue(m.ready())
            self.assertEqual(len(Hung.made), 2)
            self.assertIsNot(jobs.sandbox, live)
            self.assertIs(jobs.sandbox, Hung.made[1].client)
            self.assertIs(jobs.sandbox, jobs.sandbox)
            Hung.made[1].stop()
            m.tick()  # the second death: failed, and the off client again, the same one as before
            self.assertEqual(m.status()["executor"]["state"], "failed")
            self.assertIs(jobs.sandbox, off)
            self.assertIs(jobs.sandbox, jobs.sandbox)

    def test_stop_stops_the_executor(self):
        self.docker()
        d = self.data()
        self.ready_images(d)
        m = self.manager(d)
        m.tick()
        ex = m.executor
        self.kill_later(ex)
        pid = ex.pid
        m.stop()
        self.assertFalse(ex.alive())
        self.assertTrue(gone(pid))
        self.assertIsNone(m.executor)
        self.assertEqual(m.status()["executor"]["state"], "off")
        # stdin closed first, so it ran its own cleanup (a second `ps -aq`) before it exited
        self.assertEqual([c[:2] for c in self.argvs()].count(["ps", "-aq"]), 2)


class DetectionTest(Base):
    def test_the_monitor_asks_docker_at_most_every_ten_seconds(self):
        """Spec 5: Docker's state is cached 10 s. The monitor looks every 5 s (the executor), but runs `docker version`
        and `docker info` only when the cache is older than that."""
        from klass_app.sandbox_manager import SandboxManager
        self.docker()
        m = SandboxManager(SimpleNamespace(data_dir=self.data()))
        self.addCleanup(m.stop)
        detections = lambda: [a[0] for a in self.argvs()].count("version")  # noqa: E731
        for _ in range(4):
            m.tick()
        self.assertEqual(detections(), 1)
        self.edit(lambda st: st.update(down=True))
        m.tick()
        self.assertEqual((detections(), m.status()["docker"]["state"]), (1, "ready"))  # until the cache is 10 s old

        quick = SandboxManager(SimpleNamespace(data_dir=self.data("quick")), detect_ttl=0.3)
        self.addCleanup(quick.stop)
        quick.tick()
        quick.tick()
        self.assertEqual(detections(), 2)
        self.assertEqual(quick.status()["docker"]["state"], "stopped")
        self.edit(lambda st: st.update(down=False))
        time.sleep(0.35)
        quick.tick()
        self.assertEqual((detections(), quick.status()["docker"]["state"]), (3, "ready"))


class RoutesTest(Base):
    def test_routes(self):
        from klass_app import sandbox_manager
        from tests.helpers import Engine
        self.docker(build_seconds={NAMES["fakenet"]: 3, "": 0})
        with mock.patch.object(sandbox_manager, "DETECT_TTL", 0):  # Docker stopping shows at the next tick()
            eng = Engine(workers=False)
        self.addCleanup(eng.stop)
        status, body, _ = eng.call("GET", "/v1/sandbox")
        self.assertEqual(status, 200)
        self.assertEqual(set(body), ROUTE_KEYS)
        self.assertEqual(body["docker"]["state"], "ready")
        self.assertEqual(body["image"]["state"], "none")
        self.assertEqual(body["executor"], {"state": "off", "reason": None})
        self.assertEqual(body["owner"], owner_of(eng.data_dir))

        status, body, _ = eng.call("POST", "/v1/sandbox/prepare", {})
        self.assertEqual(status, 202)
        self.assertEqual(set(body), ROUTE_KEYS)
        self.assertEqual(body["image"]["state"], "building")
        wait_for(lambda: any(c[0] == "build" for c in self.argvs()), 10, "the first build")
        status, body, _ = eng.call("POST", "/v1/sandbox/prepare", {})
        self.assertEqual(status, 202)
        self.assertEqual(body["image"]["state"], "building")
        status, body, _ = eng.call("DELETE", "/v1/sandbox/prepare")
        self.assertEqual(status, 200)
        self.assertEqual(set(body), ROUTE_KEYS)
        wait_for(lambda: eng.call("GET", "/v1/sandbox")[1]["image"]["state"] != "building", 10, "the cancel")
        img = eng.call("GET", "/v1/sandbox")[1]["image"]
        self.assertEqual((img["state"], img["reason"]), ("failed", "cancelled"))
        builds = [c for c in self.argvs() if c[0] == "build"]
        self.assertEqual(len(builds), 1)  # the second POST did not start another

        self.edit(lambda s: s.update(down=True))
        eng.ctx.sandbox.tick()
        status, body, _ = eng.call("POST", "/v1/sandbox/prepare", {})
        self.assertEqual((status, body), (409, {"error": "docker_not_ready"}))


class WiringTest(Base):
    def test_context_owns_the_manager(self):
        from klass_app import sandbox_manager
        from tests.helpers import Engine
        self.docker()
        eng = Engine(workers=False)
        stopped = []

        def stop():
            if not stopped:
                stopped.append(1)
                eng.stop()
        self.addCleanup(stop)
        self.assertIsInstance(eng.ctx.sandbox, sandbox_manager.SandboxManager)
        self.assertEqual(self.argvs(), [])  # building the context asks Docker nothing
        self.ready_images(eng.data_dir)
        eng.ctx.sandbox.tick()
        ex = eng.ctx.sandbox.executor
        self.assertIsNotNone(ex)
        self.kill_later(ex)
        pid = ex.pid
        stop()  # Context.close() stops the sandbox first
        self.assertTrue(gone(pid))

    def test_workers_start_the_monitor(self):
        from klass_app import runner, sandbox_manager
        from klass_app.server import build_context
        from tests.helpers import data_dir_with_seed, seed_path
        self.docker(down=True)
        with mock.patch.object(sandbox_manager.SandboxManager, "start") as start, \
                mock.patch.object(runner, "BatchRunner"), mock.patch.object(runner.judgelog, "AppJudgeWorker"):
            ctx = build_context(data_dir_with_seed(), seed_path(), workers=False)  # as __main__ builds it
            self.addCleanup(ctx.close)
            start.assert_not_called()
            runner.start_workers(ctx)  # what POST /v1/workers/start does once main has pushed the keys
            start.assert_called_once_with()
            ctx2 = build_context(data_dir_with_seed(), seed_path(), workers=True)
            self.addCleanup(ctx2.close)
            self.assertEqual(start.call_count, 2)

    def test_the_runner_holds_a_batch_until_the_real_manager_is_ready(self):
        """The runner's handlers on the real manager (the fake docker, a stand-in executor): a batch started before the
        images exist is held while the prepare runs and the executor starts, and the manager's own callbacks, from its
        threads, start it with the manager's record."""
        from klass_app import runner, runview, sandbox_manager
        from tests.helpers import Engine, FakeOpenAI
        gate = threading.Event()

        class Slow(Hung):
            def start(self, timeout=30.0, keep_log=False):
                gate.wait(30)
                return self.health()

        Hung.made = []
        self.docker()
        llm = FakeOpenAI()
        self.addCleanup(llm.stop)
        with mock.patch.object(sandbox_manager, "Executor", Slow), \
                mock.patch.object(sandbox_manager.SandboxManager, "start"):  # no monitor thread: tick() by hand
            eng = Engine(workers=False)
            self.addCleanup(eng.stop)
            self.addCleanup(gate.set)
            ctx = eng.ctx
            runner.start_workers(ctx)
            self.assertEqual(runner.sandbox_mode(ctx), ("prepare", None))
            exp = ctx.app.create_experiment("e")["id"]
            ep = ctx.app.create_endpoint("fake-final", "openai_compatible", llm.base_url, "fake-final")["id"]
            bid = runner.start_batch(ctx, exp, [ep], None, rows=["DPI-0001"])
            wait_for(lambda: ctx.sandbox.status()["executor"]["state"] == "starting", 60, "the prepare to end")
            b = ctx.store.batch(bid)
            self.assertEqual((b["status"], runview.note_code(b["note"]), b["spec"]["sandbox"]),
                             ("paused", "sandbox_prep", "docker"))
            self.assertEqual(len([c for c in self.argvs() if c[0] == "build"]), 4)
            gate.set()
            wait_for(lambda: ctx.store.batch(bid)["status"] == "done", 30, "the batch to run")
            rec = ctx.sandbox.record()
            self.assertEqual(rec["source_hash"], SOURCE_HASH)
            self.assertEqual(ctx.store.batch(bid)["spec"]["app"]["sandboxes"], [rec])
            self.assertIs(ctx.batches.jobs.sandbox, Hung.made[0].client)

    def test_docker_stopping_while_the_executor_starts_ends_the_hold(self):
        """A batch held while the executor starts (the images are ready) is not left "샌드박스를 켜는 중" when Docker
        stops: the monitor's next look ends the hold like a failed prepare, with the reason from Docker's state."""
        from klass_app import runner, runview, sandbox_manager
        from tests.helpers import Engine, FakeOpenAI
        gate = threading.Event()

        class Slow(Hung):
            def start(self, timeout=30.0, keep_log=False):
                gate.wait(30)
                return self.health()

        Hung.made = []
        self.docker()
        llm = FakeOpenAI()
        self.addCleanup(llm.stop)
        with mock.patch.object(sandbox_manager, "Executor", Slow), mock.patch.object(sandbox_manager, "DETECT_TTL", 0), \
                mock.patch.object(sandbox_manager.SandboxManager, "start"):  # no monitor thread: tick() by hand
            eng = Engine(workers=False)
            self.addCleanup(eng.stop)
            self.addCleanup(gate.set)
            ctx = eng.ctx
            self.ready_images(eng.data_dir)
            runner.start_workers(ctx)
            exp = ctx.app.create_experiment("e")["id"]
            ep = ctx.app.create_endpoint("fake-final", "openai_compatible", llm.base_url, "fake-final")["id"]
            bid = runner.start_batch(ctx, exp, [ep], None, rows=["DPI-0001"])
            self.assertEqual(ctx.sandbox.status()["executor"]["state"], "starting")
            b = ctx.store.batch(bid)
            self.assertEqual((b["status"], runview.note_code(b["note"])), ("paused", "sandbox_prep"))
            ctx.sandbox.tick()  # still starting, Docker fine: the hold stays
            self.assertEqual(runview.note_code(ctx.store.batch(bid)["note"]), "sandbox_prep")

            self.edit(lambda st: st.update(down=True))
            ctx.sandbox.tick()
            b = ctx.store.batch(bid)
            self.assertEqual((b["status"], b["note"]), ("paused", runner.SANDBOX_PREP_FAILED + "docker stopped"))
            self.assertEqual(ctx.sandbox.status()["executor"]["state"], "starting")
            gate.set()  # the start answers later: the batch is no longer held, so it does not start by itself
            wait_for(lambda: ctx.sandbox.executor is not None, 10, "the start to finish")
            time.sleep(0.5)
            self.assertEqual(ctx.store.batch(bid)["status"], "paused")


if __name__ == "__main__":
    unittest.main()
