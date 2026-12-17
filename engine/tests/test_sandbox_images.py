import hashlib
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
FP = hashlib.sha256(fake_docker.PEM_CERT.encode()).hexdigest()[:16]  # the CA a prepare on the fake writes
OTHER_CERT = "-----BEGIN CERTIFICATE-----\nYW5vdGhlci1pbnN0YWxs\n-----END CERTIFICATE-----\n"
OTHER_FP = hashlib.sha256(OTHER_CERT.encode()).hexdigest()[:16]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bin = os.path.join(self.tmp.name, "bin")
        self.data = os.path.join(self.tmp.name, "data")
        os.makedirs(self.bin)
        os.makedirs(self.data)
        self.calls = os.path.join(self.tmp.name, "calls.jsonl")
        self.names = si.image_names(TAG, FP)

    def ca(self, data=None, crt=fake_docker.PEM_CERT):
        """The CA a finished prepare leaves in a data dir (a fake key and cert)."""
        cadir = os.path.join(data or self.data, "sandbox", "ca")
        os.makedirs(cadir, mode=0o700, exist_ok=True)
        with open(os.path.join(cadir, "sandbox-ca.crt"), "w") as f:
            f.write(crt)
        with open(os.path.join(cadir, "sandbox-ca.key"), "w") as f:
            f.write(fake_docker.PEM_KEY)
        os.chmod(os.path.join(cadir, "sandbox-ca.key"), 0o600)

    def docker(self, **state):
        state.setdefault("calls_file", self.calls)
        return fake_docker.install(self.bin, state)

    def argvs(self):
        if not os.path.exists(self.calls):
            return []
        with open(self.calls) as f:
            return [json.loads(l) for l in f if l.strip()]

    def prepare(self, docker, tag=TAG, on_change=None, data=None):
        return si.Prepare(docker, ENGINE, data or self.data, tag, on_change=on_change)

    def run_to_end(self, docker, tag=TAG, data=None):
        p = self.prepare(docker, tag, data=data)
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
        """fakenet and base hold no CA and are shared by tag; sandbox and office carry the install's CA in their tag."""
        self.assertEqual(self.names, {
            "fakenet": "klassify-fakenet:" + TAG, "base": "klassify-sandbox-base:" + TAG,
            "sandbox": "klassify-sandbox:%s-%s" % (TAG, FP), "office": "klassify-sandbox-office:%s-%s" % (TAG, FP)})

    def test_names_for_needs_the_whole_ca(self):
        self.assertIsNone(si.names_for(self.data, TAG))  # no CA yet: the CA-bearing images cannot be named
        self.ca()
        self.assertEqual(si.names_for(self.data, TAG), self.names)
        os.remove(os.path.join(self.data, "sandbox", "ca", "sandbox-ca.key"))
        self.assertIsNone(si.names_for(self.data, TAG))  # a lone half is no CA: prepare makes both again
        other = os.path.join(self.tmp.name, "other")
        self.ca(other, OTHER_CERT)
        self.assertEqual(si.names_for(other, TAG), si.image_names(TAG, OTHER_FP))

    def mine(self, fp=FP):
        """Image meta of a CA-bearing image built for the CA `fp`."""
        return {"Labels": {"klassify.sandbox": "1", "klassify.sandbox.ca": fp}, "Size": 100}

    def test_status_ready_stale_none(self):
        d = self.docker()
        names = self.names
        current = {n: "sha256:" + k for k, n in names.items()}
        shared = {n: {"Labels": {"klassify.sandbox": "1"}, "Size": 100} for n in (names["fakenet"], names["base"])}
        self.assertEqual(si.status(d, TAG, self.data),
                         {"state": "none", "images": {}, "size_bytes": None, "names": None})
        self.docker(images=current, image_meta=dict(shared, **{names["sandbox"]: self.mine(), names["office"]: self.mine()}))
        self.assertEqual(si.status(d, TAG, self.data)["state"], "none")  # no CA here: nothing can be ours
        self.ca()
        s = si.status(d, TAG, self.data)
        self.assertEqual(s["state"], "ready")
        self.assertEqual(s["size_bytes"], 200)  # office + fakenet; the rest is shared layers
        self.assertEqual(set(s["images"]), set(names.values()))
        self.assertEqual(s["names"], names)

        # another install's images on the same daemon: not ours, so not stale either
        other = si.image_names(TAG, OTHER_FP)
        self.docker(images={other["sandbox"]: "sha256:o1", other["office"]: "sha256:o2"},
                    image_meta={other["sandbox"]: self.mine(OTHER_FP), other["office"]: self.mine(OTHER_FP)})
        self.assertEqual(si.status(d, TAG, self.data)["state"], "none")
        # this install's images from an older app: stale
        self.docker(images={"klassify-sandbox:old1-" + FP: "sha256:x"},
                    image_meta={"klassify-sandbox:old1-" + FP: self.mine()})
        self.assertEqual(si.status(d, TAG, self.data)["state"], "stale")
        # some of the current ones gone: none, not stale (the app did not change)
        del current[names["office"]]
        self.docker(images=current, image_meta=dict(shared, **{names["sandbox"]: self.mine()}))
        s = si.status(d, TAG, self.data)
        self.assertEqual((s["state"], s["size_bytes"]), ("none", None))

    def ready_meta(self, office, fakenet):
        """A ready set whose office and fakenet carry the given meta."""
        n = self.names
        self.ca()
        meta = {n["sandbox"]: self.mine(), n["base"]: {"Labels": {"klassify.sandbox": "1"}},
                n["office"]: dict(self.mine(), **office), n["fakenet"]: dict({"Labels": {"klassify.sandbox": "1"}}, **fakenet)}
        return self.docker(images={v: "sha256:" + k for k, v in n.items()}, image_meta=meta)

    def test_size_is_the_unpacked_ls_size_not_the_compressed_inspect_size(self):
        d = self.ready_meta({"Size": 330428620, "LsSize": "1.4GB"}, {"Size": 46168972, "LsSize": "214MB"})
        self.assertEqual(si.status(d, TAG, self.data)["size_bytes"], 1614000000)
        ls = [a for a in self.argvs() if a[:2] == ["image", "ls"]]
        self.assertIn(["image", "ls", "--filter", "reference=" + self.names["office"], "--format", "{{.Size}}"], ls)

    def test_size_falls_back_to_inspect_when_ls_is_unparsable(self):
        d = self.ready_meta({"Size": 300, "LsSize": "lots"}, {"Size": 40, "LsSize": "214MB"})
        self.assertEqual(si.status(d, TAG, self.data)["size_bytes"], 300 + 214000000)

    def test_parse_size(self):
        for text, want in (("1.4GB", 1400000000), ("214MB", 214000000), ("985MB", 985000000), ("5.3kB", 5300),
                           ("0B", 0), ("12B", 12), (" 2 GB ", 2000000000), ("1.5TB", 1500000000000)):
            self.assertEqual(si.parse_size(text), want, text)
        for text in ("", None, "1.4", "GB", "1.4GiB", "-3MB", "1.4 GB 2", "1,4GB", "N/A"):
            self.assertIsNone(si.parse_size(text), text)

    def test_status_matches_the_ca(self):
        d = self.docker()
        self.run_to_end(d)
        self.assertEqual(si.status(d, TAG, self.data)["state"], "ready")
        self.assertEqual(si.status(d, TAG, self.data)["size_bytes"], 2000000)
        builds = [a for a in self.argvs() if a[0] == "build"]
        self.assertEqual([b[b.index("-t") + 1] for b in builds if "klassify.sandbox.ca=" + FP in b],
                         [self.names["sandbox"], self.names["office"]])

        # the label stays a second guard: an image under our name that carries another CA is not ready
        def relabel(st):
            st["image_meta"][self.names["office"]]["Labels"]["klassify.sandbox.ca"] = OTHER_FP
        fake_docker.edit(os.path.join(self.bin, "state.json"), relabel)
        self.assertEqual(si.status(d, TAG, self.data)["state"], "none")
        self.run_to_end(d)
        self.assertEqual(si.status(d, TAG, self.data)["state"], "ready")

        crt = os.path.join(self.data, "sandbox", "ca", "sandbox-ca.crt")
        with open(crt, "a") as f:
            f.write("# changed\n")
        self.assertEqual(si.status(d, TAG, self.data)["state"], "none")  # a new CA: its images are not made yet
        os.remove(crt)
        self.assertEqual(si.status(d, TAG, self.data), {"state": "none", "images": {}, "size_bytes": None, "names": None})

    def test_status_docker_down_is_none(self):
        self.ca()
        self.assertEqual(si.status(self.docker(down=True), TAG, self.data)["state"], "none")

    def test_two_installs_on_one_daemon_keep_their_own_images(self):
        """Install B (its own data dir, so its own CA) prepares on the daemon A uses: A's CA-bearing images are not
        retagged or removed, so A stays ready and its sandboxes keep trusting A's CA. The CA-free layers are shared."""
        d = self.docker()
        a, b = self.data, os.path.join(self.tmp.name, "b")
        os.makedirs(b)
        _, snap = self.run_to_end(d, data=a)
        self.assertEqual(snap["state"], "done")
        ids_a = {n: self.state()["images"][n] for n in self.names.values()}
        fake_docker.edit(os.path.join(self.bin, "state.json"),
                         lambda st: st.update(run_stdout=fake_docker.PEM_KEY + OTHER_CERT))
        _, snap = self.run_to_end(d, data=b)
        self.assertEqual(snap["state"], "done")
        names_b = si.image_names(TAG, OTHER_FP)
        self.assertEqual(si.names_for(b, TAG), names_b)
        self.assertEqual((names_b["fakenet"], names_b["base"]), (self.names["fakenet"], self.names["base"]))
        self.assertNotEqual((names_b["sandbox"], names_b["office"]), (self.names["sandbox"], self.names["office"]))
        st_a, st_b = si.status(d, TAG, a), si.status(d, TAG, b)
        self.assertEqual((st_a["state"], st_b["state"]), ("ready", "ready"))
        self.assertEqual({n: self.state()["images"][n] for n in self.names.values()}, ids_a)
        labels = self.state()["image_meta"]
        self.assertEqual(labels[self.names["sandbox"]]["Labels"]["klassify.sandbox.ca"], FP)
        self.assertEqual(labels[names_b["sandbox"]]["Labels"]["klassify.sandbox.ca"], OTHER_FP)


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
        self.assertEqual(si.status(d, TAG, self.data)["state"], "ready")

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
        """After a prepare that is done, only this install's older CA-bearing images (its CA label, another tag) and
        the CA-free layers of another source tag go. Another install's CA-bearing images stay, whatever their tag."""
        ca = lambda fp: {"Labels": {"klassify.sandbox": "1", "klassify.sandbox.ca": fp}}  # noqa: E731
        free = {"Labels": {"klassify.sandbox": "1"}}
        mine_old = {"klassify-sandbox:old1-" + FP: ca(FP), "klassify-sandbox-office:old1-" + FP: ca(FP),
                    "klassify-sandbox:old0": ca(FP)}  # the last one: this install's, named before the CA was in the tag
        free_old = {"klassify-fakenet:old1": free, "klassify-sandbox-base:old1": free}
        others = {"klassify-sandbox:%s-%s" % (TAG, OTHER_FP): ca(OTHER_FP),
                  "klassify-sandbox-office:old1-" + OTHER_FP: ca(OTHER_FP), "klassify-sandbox:old0b": ca(OTHER_FP)}
        meta = dict(mine_old, **free_old, **others)
        images = dict({n: "sha256:" + n for n in meta}, **{"ubuntu:24.04": "sha256:u"})
        d = self.docker(images=images, image_meta=meta,
                        build_log="no space left on device\n", build_exit={self.names["office"]: 1})
        _, snap = self.run_to_end(d)
        self.assertEqual(snap["state"], "failed")
        self.assertTrue(set(images) <= set(self.state()["images"]))  # a failed prepare removes nothing
        d = self.docker(images=images, image_meta=meta)
        _, snap = self.run_to_end(d)
        self.assertEqual(snap["state"], "done")
        left = set(self.state()["images"])
        self.assertFalse((set(mine_old) | set(free_old)) & left)
        self.assertTrue(set(others) <= left)
        self.assertIn("ubuntu:24.04", left)
        self.assertTrue(set(self.names.values()) <= left)
        removed = [a[2] for a in self.argvs() if a[:2] == ["image", "rm"]]
        self.assertEqual(sorted(removed), sorted(set(mine_old) | set(free_old)))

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
