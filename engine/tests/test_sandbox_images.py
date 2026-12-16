import json
import os
import stat
import tempfile
import threading
import time
import unittest

from klass_app import sandbox_images as si
from tests import fake_docker

TAG = "abcdef123456"
ENGINE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bin = os.path.join(self.tmp.name, "bin")
        self.data = os.path.join(self.tmp.name, "data")
        os.makedirs(self.bin)
        os.makedirs(self.data)
        self.calls = os.path.join(self.tmp.name, "calls.jsonl")
        self.names = si.image_names(TAG)

    def docker(self, **state):
        state.setdefault("calls_file", self.calls)
        return fake_docker.install(self.bin, state)

    def argvs(self):
        if not os.path.exists(self.calls):
            return []
        with open(self.calls) as f:
            return [json.loads(l) for l in f if l.strip()]

    def prepare(self, docker, tag=TAG, on_change=None):
        return si.Prepare(docker, ENGINE, self.data, tag, on_change=on_change)

    def run_to_end(self, docker, tag=TAG):
        p = self.prepare(docker, tag)
        p.start()
        p.join(20)
        return p, p.snapshot()

    @staticmethod
    def read(path):
        with open(path) as f:
            return f.read()

    def state(self):
        with open(os.path.join(self.bin, "state.json")) as f:
            return json.load(f)


class NamesAndStatus(Base):
    def test_names(self):
        self.assertEqual(self.names, {
            "fakenet": "klassify-fakenet:" + TAG, "base": "klassify-sandbox-base:" + TAG,
            "sandbox": "klassify-sandbox:" + TAG, "office": "klassify-sandbox-office:" + TAG})

    def test_status_ready_stale_none(self):
        d = self.docker()
        self.assertEqual(si.status(d, TAG), {"state": "none", "images": {}, "size_bytes": None})
        self.docker(images={"klassify-sandbox:old": "sha256:x"},
                    image_meta={"klassify-sandbox:old": {"Labels": {"klassify.sandbox": "1"}}})
        self.assertEqual(si.status(d, TAG)["state"], "stale")
        names = self.names
        imgs = {n: "sha256:" + k for k, n in names.items()}
        self.docker(images=imgs, image_meta={n: {"Size": 100} for n in names.values()})
        s = si.status(d, TAG)
        self.assertEqual(s["state"], "ready")
        self.assertEqual(s["size_bytes"], 200)  # office + fakenet; the rest is shared layers
        self.assertEqual(set(s["images"]), set(names.values()))
        del imgs[names["office"]]
        self.docker(images=imgs)
        s = si.status(d, TAG)
        self.assertEqual((s["state"], s["size_bytes"]), ("none", None))

    def test_status_matches_the_ca(self):
        d = self.docker()
        self.run_to_end(d)
        self.assertEqual(si.status(d, TAG, self.data)["state"], "ready")
        self.assertEqual(si.status(d, TAG, self.data)["size_bytes"], 2000000)
        builds = [a for a in self.argvs() if a[0] == "build"]
        self.assertEqual(len([b for b in builds if any(x.startswith("klassify.sandbox.ca=") for x in b)]), 2)
        crt = os.path.join(self.data, "sandbox", "ca", "sandbox-ca.crt")
        with open(crt, "a") as f:
            f.write("# changed\n")
        self.assertEqual(si.status(d, TAG, self.data)["state"], "stale")
        self.assertEqual(si.status(d, TAG)["state"], "ready")
        os.remove(crt)
        self.assertEqual(si.status(d, TAG, self.data)["state"], "stale")

    def test_status_docker_down_is_none(self):
        self.assertEqual(si.status(self.docker(down=True), TAG)["state"], "none")


class PrepareTest(Base):
    def test_steps_run_in_order_with_labels(self):
        d = self.docker()
        seen = []
        p = self.prepare(d, on_change=seen.append)
        p.start()
        p.join(20)
        snap = p.snapshot()
        self.assertEqual((snap["state"], snap["step"], snap["steps"]), ("done", 5, 5))
        self.assertEqual(seen[-1]["state"], "done")
        self.assertEqual([s["step_name"] for s in seen if s["state"] == "building"][:5],
                         ["fakenet", "ca", "base", "ca_layer", "office"])
        builds = [a for a in self.argvs() if a[0] == "build"]
        self.assertEqual(len(builds), 4)
        n = self.names
        sb = os.path.join(ENGINE, "sandbox")
        for b in builds:
            self.assertIn("klassify.sandbox=1", b)
            self.assertIn("klassify.sandbox.source=" + TAG, b)
            self.assertIn("--progress=plain", b)
        self.assertEqual([b[b.index("-t") + 1] for b in builds], [n["fakenet"], n["base"], n["sandbox"], n["office"]])
        self.assertEqual(builds[0][-1], os.path.join(sb, "net"))
        self.assertEqual(builds[1][-1], sb)
        self.assertEqual(builds[1][builds[1].index("-f") + 1], os.path.join(sb, "image", "Dockerfile"))
        ca = os.path.join(self.data, "sandbox", "ca-build")
        self.assertEqual(builds[2][-1], ca)
        self.assertEqual(builds[2][builds[2].index("--build-arg") + 1], "BASE=" + n["base"])
        self.assertEqual(builds[3][builds[3].index("--build-arg") + 1], "BASE=" + n["sandbox"])
        self.assertEqual(builds[3][-1], sb)
        self.assertEqual(os.listdir(ca), ["sandbox-ca.crt"])
        order = [a[0] for a in self.argvs() if a[0] in ("build", "run")]
        self.assertEqual(order, ["build", "run", "build", "build", "build"])
        self.assertEqual(si.status(d, TAG)["state"], "ready")

    def test_ca_made_once_key_0600(self):
        d = self.docker()
        self.run_to_end(d)
        self.run_to_end(d)
        self.assertEqual(len([a for a in self.argvs() if a[0] == "run"]), 1)
        run = [a for a in self.argvs() if a[0] == "run"][0]
        self.assertIn("--network", run)
        self.assertIn("none", run)
        self.assertEqual(run[run.index("--log-driver") + 1], "none")
        cadir = os.path.join(self.data, "sandbox", "ca")
        key = os.path.join(cadir, "sandbox-ca.key")
        self.assertEqual(stat.S_IMODE(os.stat(key).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(cadir).st_mode), 0o700)
        self.assertIn("BEGIN PRIVATE KEY", self.read(key))
        self.assertNotIn("PRIVATE", self.read(os.path.join(cadir, "sandbox-ca.crt")))
        self.assertEqual(sorted(os.listdir(cadir)), ["sandbox-ca.crt", "sandbox-ca.key"])
        self.assertNotIn("PRIVATE", json.dumps(self.argvs()))

    def test_one_half_of_the_ca_regenerates_both(self):
        d = self.docker()
        self.run_to_end(d)
        os.remove(os.path.join(self.data, "sandbox", "ca", "sandbox-ca.key"))
        self.run_to_end(d)
        self.assertEqual(len([a for a in self.argvs() if a[0] == "run"]), 2)
        self.assertTrue(os.path.exists(os.path.join(self.data, "sandbox", "ca", "sandbox-ca.key")))

    def test_failure_reasons(self):
        cases = [
            ("network", "Temporary failure resolving 'archive.ubuntu.com'\n"),
            ("network", "dial tcp: i/o timeout\n"),
            ("network", "dial tcp: lookup registry-1.docker.io: no such host\n"),
            ("disk", "write /var/lib: no space left on device\n"),
            ("docker", "Cannot connect to the Docker daemon at unix:///x. Is the docker daemon running?\n"),
            ("other", "something odd happened\n"),
        ]
        for reason, log in cases:
            with self.subTest(reason=reason, log=log):
                d = self.docker(build_log=log, build_exit={self.names["fakenet"]: 1}, images={})
                p, snap = self.run_to_end(d)
                self.assertEqual((snap["state"], snap["reason"]), ("failed", reason))
                self.assertEqual(snap["step_name"], "fakenet")
                self.assertIn(log.strip()[:20], snap["detail"])
                with open(os.path.join(self.data, "sandbox", "state.json")) as f:
                    st = json.load(f)
                self.assertEqual(st["reason"], reason)
                self.assertTrue(st["failed_at"])
                self.assertEqual(si.last_failure(self.data)["reason"], reason)
        self.docker()
        self.run_to_end(self.docker())
        self.assertFalse(os.path.exists(os.path.join(self.data, "sandbox", "state.json")))
        self.assertIsNone(si.last_failure(self.data))

    def test_other_detail_is_last_400_chars(self):
        log = "x" * 1000 + "END"
        d = self.docker(build_log=log, build_exit={self.names["fakenet"]: 1})
        _, snap = self.run_to_end(d)
        self.assertEqual(snap["reason"], "other")
        self.assertEqual(len(snap["detail"]), 400)
        self.assertTrue(snap["detail"].endswith("END"))

    def test_ca_failure_never_leaks_stdout(self):
        d = self.docker(run_exit=1, run_stderr="openssl: boom\n")
        _, snap = self.run_to_end(d)
        self.assertEqual((snap["state"], snap["step_name"]), ("failed", "ca"))
        self.assertIn("boom", snap["detail"])
        blob = json.dumps(snap) + self.read(os.path.join(self.data, "sandbox", "state.json"))
        self.assertNotIn("PRIVATE", blob)
        self.assertFalse(os.path.exists(os.path.join(self.data, "sandbox", "ca", "sandbox-ca.key")))

    def test_ca_garbage_output_fails_without_echoing_it(self):
        d = self.docker(run_stdout="hello secret-ish\n")
        _, snap = self.run_to_end(d)
        self.assertEqual(snap["state"], "failed")
        self.assertNotIn("secret-ish", json.dumps(snap))

    def test_docker_missing_is_reason_docker(self):
        p = self.prepare(os.path.join(self.tmp.name, "nope"))
        p.start()
        p.join(10)
        self.assertEqual((p.snapshot()["state"], p.snapshot()["reason"]), ("failed", "docker"))

    def test_cancel_stops_the_build(self):
        d = self.docker(build_seconds=30)
        p = self.prepare(d)
        p.start()
        time.sleep(0.6)
        t0 = time.time()
        p.cancel()
        p.join(5)
        self.assertLess(time.time() - t0, 2)
        snap = p.snapshot()
        self.assertEqual((snap["state"], snap["reason"]), ("cancelled", "cancelled"))
        self.assertFalse(os.path.exists(os.path.join(self.data, "sandbox", "state.json")))

    def test_cancel_after_done_is_a_noop_and_start_while_building_is_too(self):
        d = self.docker(build_seconds=1)
        p = self.prepare(d)
        p.start()
        time.sleep(0.2)
        self.assertEqual(p.start()["state"], "building")
        p.join(30)
        self.assertEqual(p.snapshot()["state"], "done")
        p.cancel()
        self.assertEqual(p.snapshot()["state"], "done")
        self.assertEqual(len([a for a in self.argvs() if a[0] == "build"]), 4)

    def test_old_tags_removed_after_success_only(self):
        old = {"klassify-sandbox:old1": "sha256:o1", "klassify-fakenet:old1": "sha256:o2"}
        meta = {n: {"Labels": {"klassify.sandbox": "1"}} for n in old}
        other = {"ubuntu:24.04": "sha256:u"}
        d = self.docker(images=dict(old, **other), image_meta=meta,
                        build_log="no space left on device\n", build_exit={self.names["office"]: 1})
        _, snap = self.run_to_end(d)
        self.assertEqual(snap["state"], "failed")
        self.assertTrue(set(old) <= set(self.state()["images"]))
        d = self.docker(images=dict(old, **other), image_meta=meta)
        _, snap = self.run_to_end(d)
        self.assertEqual(snap["state"], "done")
        left = set(self.state()["images"])
        self.assertFalse(set(old) & left)
        self.assertIn("ubuntu:24.04", left)
        self.assertTrue(set(self.names.values()) <= left)

    def test_docker_none_fails_with_reason_docker(self):
        p = self.prepare(None)
        p.start()
        p.join(10)
        self.assertEqual((p.snapshot()["state"], p.snapshot()["reason"]), ("failed", "docker"))

    def test_docker_calls_use_the_minimal_env(self):
        from klass_app import sandbox_docker as sd
        self.assertIn("PATH", sd.docker_env())


if __name__ == "__main__":
    unittest.main()
