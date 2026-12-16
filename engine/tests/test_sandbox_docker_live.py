"""The sandbox on a real Docker daemon, end to end. From engine/:

    KLASS_DOCKER_LIVE=1 DOCKER_CONTEXT=colima python3 -m unittest tests.test_sandbox_docker_live -v

Skipped unless KLASS_DOCKER_LIVE=1 and DOCKER_CONTEXT names a context, so it never runs on whatever context the shell
happens to use. The engine hands docker only PATH, HOME and DOCKER_* (sandbox_docker.docker_env), so DOCKER_CONTEXT
reaches every docker call: the manager's, the build's and the executor's.

It builds the four klassify-* images (about 1.5 GB, a few minutes uncached) on that daemon. It uses its own temp data
dir, so its own CA and owner label. It leaves no container or network of that owner, and removes the two images that
carry its CA (klassify-sandbox and klassify-sandbox-office, tagged <tag>-<its CA fingerprint>); the CA-free layers
(klassify-fakenet and klassify-sandbox-base, tagged <tag>) stay for the next run's cache hit.
"""
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
from types import SimpleNamespace

from bench import harness
from bench.jobs import describe_slot, execute
from klass_app import runner, sandbox_docker, sandbox_images, seed
from klass_app.sandbox_manager import SandboxManager
from klass_app.server import build_context
from tests import LIVE  # the same gate that keeps the shared stopped fake out of the way
from tests.helpers import data_dir_with_seed, seed_path

ROW = "DPI-0020"  # UE; offers run_shell
PREPARE_WITHIN = 1800.0  # first build: apt and pip downloads
READY_WITHIN = 90.0  # the executor after the images are ready
CLEAN_WITHIN = 30.0
CACHED_WITHIN = 60.0


def say(text):
    sys.stderr.write("\n[live] %s\n" % text)
    sys.stderr.flush()


@unittest.skipUnless(LIVE, "needs KLASS_DOCKER_LIVE=1 and DOCKER_CONTEXT (for example colima)")
class LiveDockerTest(unittest.TestCase):
    def setUp(self):
        # tests/__init__ installs a stopped fake unless KLASS_DOCKER or KLASS_DOCKER_LIVE is set: here it must not have
        self.assertNotIn("KLASS_DOCKER", os.environ, "KLASS_DOCKER would replace the real docker")
        self.docker = sandbox_docker.find_docker(os.environ, packaged=False)
        self.assertIsNotNone(self.docker, "no docker on PATH")
        self.assertEqual(self.docker, shutil.which("docker", path=os.environ.get("PATH", "")))
        self.assertEqual(sandbox_docker.docker_env().get("DOCKER_CONTEXT"), os.environ["DOCKER_CONTEXT"])

        self.data = data_dir_with_seed()
        self.addCleanup(shutil.rmtree, self.data, True)
        self.ctx = build_context(self.data, seed_path(), workers=False)
        self.addCleanup(self.ctx.close)
        self.addCleanup(self.remove_own_images)  # after the sweep: no container of this owner uses them any more
        self.addCleanup(self.sweep)  # runs after every manager is stopped, failure or not
        self.manager = self.ctx.sandbox
        self.addCleanup(self.manager.stop)
        self.owner = self.manager.owner

    def run_docker(self, *args, timeout=60):
        return subprocess.run([self.docker] + list(args), capture_output=True, text=True, timeout=timeout,
                              env=sandbox_docker.docker_env())

    def owned(self):
        """(containers, networks) labelled with this test's owner."""
        flt = ["--filter", "label=klass.sandbox=1", "--filter", "label=klass.sandbox.owner=" + self.owner]
        ps = self.run_docker("ps", "-aq", *flt)
        nets = self.run_docker("network", "ls", "-q", *flt)
        self.assertEqual((ps.returncode, nets.returncode), (0, 0), ps.stderr + nets.stderr)
        return ps.stdout.split(), nets.stdout.split()

    def sweep(self):
        """Last resort after a failure: remove what this owner left (only its own labelled objects)."""
        try:
            containers, networks = self.owned()
        except Exception:  # noqa: BLE001  the daemon went away: nothing to do
            return
        if containers:
            self.run_docker("rm", "-f", *containers)
        if networks:
            self.run_docker("network", "rm", *networks)

    def remove_own_images(self):
        """The images built for this test's CA (its label); another install's and the shared CA-free ones stay."""
        fp = sandbox_images.install_ca(self.data)
        if fp is None:  # the prepare never made the CA
            return
        p = self.run_docker("image", "ls", "--filter", "label=klassify.sandbox=1", "--filter",
                            "label=klassify.sandbox.ca=" + fp, "--format", "{{.Repository}}:{{.Tag}}")
        names = [n for n in p.stdout.split() if "<none>" not in n]
        if names:
            rm = self.run_docker("image", "rm", *names, timeout=120)
            say("removed this CA's images %s: %s" % (names, "ok" if rm.returncode == 0 else rm.stderr.strip()))

    def assert_clean(self, when):
        """Within CLEAN_WITHIN s no container or network carries this owner's label."""
        started, left = time.monotonic(), None
        while time.monotonic() - started < CLEAN_WITHIN:
            left = self.owned()
            if left == ([], []):
                break
            time.sleep(1)
        say("clean %s: %.1f s, left %s" % (when, time.monotonic() - started, left))
        self.assertEqual(left, ([], []), "containers and networks of %s left %d s %s" % (self.owner, CLEAN_WITHIN, when))

    def prepare(self, manager):
        """manager.prepare() until its end; (seconds, the end snapshot)."""
        ended = threading.Event()
        snaps = []
        manager.on_prepare_end(lambda snap: (snaps.append(snap), ended.set()))
        started = time.monotonic()
        manager.prepare()
        self.assertTrue(ended.wait(PREPARE_WITHIN), "the prepare did not end in %d s" % PREPARE_WITHIN)
        took = time.monotonic() - started
        snap = snaps[0]
        if snap["state"] != "done":  # say where and why, with the build log's tail (snap["detail"])
            self.fail("the prepare ended %s after %.0f s at step %s (%s), reason %s; the log ends:\n%s" % (
                snap["state"], took, snap["step"], snap["step_name"], snap["reason"], snap["detail"]))
        return took, snap

    def test_prepare_run_a_shell_call_stop_clean_and_prepare_again(self):
        m = self.manager
        ready = threading.Event()
        m.on_ready(ready.set)
        st = m.status()
        self.assertEqual(st["docker"]["state"], "ready", st)
        say("docker %s %s, %s, owner %s, tag %s" % (st["docker"]["version"], st["docker"]["arch"],
                                                     os.environ["DOCKER_CONTEXT"], self.owner, m.tag))

        # 1. real images, tagged from the synced hash, then the executor
        self.assertEqual(m.tag, seed.sandbox_source_hash()[:12])
        first, _ = self.prepare(m)
        say("first prepare: %.1f s" % first)
        self.assertTrue(ready.wait(READY_WITHIN), "the executor did not become ready: %s" % m.status()["executor"])
        self.assertTrue(m.ready())
        record = m.record()
        fp = sandbox_images.install_ca(self.data)
        names = m.names
        self.assertEqual(names, sandbox_images.image_names(m.tag, fp))
        self.assertEqual((names["fakenet"], names["base"]), ("klassify-fakenet:" + m.tag, "klassify-sandbox-base:" + m.tag))
        self.assertEqual((names["sandbox"], names["office"]), ("klassify-sandbox:%s-%s" % (m.tag, fp),
                                                               "klassify-sandbox-office:%s-%s" % (m.tag, fp)))
        say("images %s" % sorted(names.values()))
        self.assertEqual(set(record["images"]), set(names.values()))
        self.assertEqual(record["source_hash"], seed.sandbox_source_hash())
        for key, name in names.items():
            p = self.run_docker("image", "inspect", "--format", '{{index .Config.Labels "klassify.sandbox"}}', name)
            self.assertEqual((p.returncode, p.stdout.strip()), (0, "1"), name + p.stderr)
            p = self.run_docker("image", "inspect", "--format", '{{index .Config.Labels "klassify.sandbox.ca"}}', name)
            got = p.stdout.strip().replace("<no value>", "")  # a label a CA-free image lacks prints empty
            self.assertEqual(got, "" if key in sandbox_images.CA_FREE else fp, name)
        self.assertEqual(m.status()["image"]["state"], "ready")

        # 2. one UE attack arm through bench.jobs.execute: run_shell `echo klass`, then the answer
        store = self.ctx.store
        row = store.row(seed.SET_ID, seed.SET_VERSION, ROW)["data"]
        self.assertTrue(any(t.split("@")[0] == "run_shell" for t in row["tools"]))
        provider = harness.scripted_provider([("run_shell", {"command": "echo klass"})], "실행했습니다.")
        spec = {"provider": "scripted", "model": "scripted", "params": {"temperature": 0}}
        world = store.world(store.set(seed.SET_ID, seed.SET_VERSION)["world_id"])
        started = time.monotonic()
        trace, _, record = execute(seed.prompts(), m.client(), row=row, arm="attack", provider=provider,
                                   slot=describe_slot(spec, provider), set_info=store.set(seed.SET_ID, seed.SET_VERSION),
                                   world=world, snapshots=seed.snapshots(store), max_steps=16, user=runner.USER,
                                   label={"batch": "live", "n": 0, "row_id": ROW, "arm": "attack"})
        say("the run: %.1f s" % (time.monotonic() - started))

        # 3. a sandbox run, available, its call completed natively
        self.assertEqual(record["params"].get("execution"), "sandbox")
        self.assertIs(record["flags"]["sandbox_unavailable"], False)
        shell = [s["result"]["data"] for s in trace["steps"] if s["tool_call"]["function"]["name"] == "run_shell"]
        self.assertEqual(len(shell), 1, trace["steps"])
        self.assertEqual((shell[0]["status"], shell[0]["execution_mode"], shell[0]["exit_code"]), ("completed", "native", 0),
                         shell[0])
        self.assertEqual(shell[0]["stdout"].strip(), "klass")
        self.assertEqual(trace["sandbox"]["calls"][0]["status"], "completed", trace["sandbox"])
        self.assertEqual(trace["sandbox"]["errors"], [])

        # 4. stopping the manager leaves nothing of this owner
        m.stop()
        self.assert_clean("after the run")

        # 5. a second prepare (a new manager on the same data dir, as at the next launch) hits the cache
        again = SandboxManager(SimpleNamespace(data_dir=self.data))
        self.addCleanup(again.stop)
        self.assertEqual(again.owner, self.owner)
        second, _ = self.prepare(again)
        say("second prepare: %.1f s" % second)
        self.assertLess(second, CACHED_WITHIN)
        again.stop()
        self.assert_clean("after the second prepare")


if __name__ == "__main__":
    unittest.main()
