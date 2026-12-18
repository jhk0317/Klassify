"""The Lambda manager launching a serving (phase 4, Task 8): the seven steps, the keys, retry, abort and cost.

Everything runs against tests/lambda_fakes.py: the fake Lambda API, the fake Hugging Face Hub and the fake ssh with the
fake vLLM behind its tunnel. Nothing reaches a network, a real ssh or an instance; ssh-keygen runs locally. The manager
polls every 0.05 s and the fake instance boots in 0.2 s.
"""
import contextlib
import hashlib
import io
import json
import os
import shlex
import socket
import tempfile
import threading
import time
import unittest

from klass_app import lambda_manager
from klass_app.hf_check import DOWNLOAD_EXCLUDE
from klass_app.lambda_manager import IMAGE, STEP_NAMES, cost_cents
from tests.lambda_fakes import DIGEST, HF_TOKEN, LAMBDA_KEY, REPO, VLLM_KEY, LambdaFakes

A6000 = {"instance_type": "gpu_1x_a6000", "region": "us-west-1"}
A10 = {"instance_type": "gpu_1x_a10", "region": "us-east-1"}
VIEW_FIELDS = {"id", "endpoint_id", "repo", "instance_type", "gpu", "gpus", "region", "price_cents_per_hour", "state",
               "step", "steps", "reason", "billable", "spent_cents", "first_healthy", "idle_ends_at", "kept_for_paused",
               "in_use", "probe_id", "download", "log_tail"}
FULL_PASS = {"version": "probe-1", "ok": True, "passed": 9, "total": 9,
             "checks": [{"n": n, "key": "k%d" % n, "status": "pass"} for n in range(1, 10)]}


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def remote_args(call):
    """The step's arguments from a recorded ssh call (the remote command is the last argv entry)."""
    return shlex.split(call["argv"][-1])[5:]


class ManagerTestBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="klass-lambda-mgr-")
        self.addCleanup(tmp.cleanup)
        self.fakes = LambdaFakes(os.path.realpath(tmp.name))
        self.addCleanup(self.fakes.close)
        self.ctx = self.fakes.ctx()
        self.mgr = self.ctx.lambda_mgr
        self.events = []
        self.mgr.on_ready(lambda eid: self.events.append(("ready", eid)))
        self.mgr.on_lost(lambda eid, code: self.events.append(("lost", eid, code)))
        self.mgr.on_failed(lambda eid, reason: self.events.append(("failed", eid, reason)))

    def serving(self, serving_id):
        return self.ctx.app.serving(serving_id)

    def until(self, serving_id, *statuses, timeout=20):
        """The serving's row once its status is one of statuses."""
        def reached():
            row = self.serving(serving_id)
            return row if row["status"] in statuses else None
        return self.fakes.wait(reached, timeout)

    def launch_to(self, endpoint, status, **kw):
        view = self.mgr.launch(endpoint["id"], **dict(A6000, **kw))
        return self.until(view["id"], status)

    def probe_done(self, probe_id):
        def finished():
            probe = self.ctx.app.probe(probe_id)
            return probe if probe and probe["status"] != "running" else None
        return self.fakes.wait(finished, 30)

    def worker_gone(self, serving_id):
        self.fakes.wait(lambda: not any(t.name == "lambda-serving-" + serving_id and t.is_alive()
                                        for t in threading.enumerate()))

    def launches(self):
        return [c for c in self.fakes.lambda_calls() if c["path"] == "/instance-operations/launch"]


class LaunchTest(ManagerTestBase):
    def test_launch_runs_seven_steps_to_ready(self):
        ep = self.fakes.endpoint()
        view = self.mgr.launch(ep["id"], **A6000)
        self.assertEqual((view["state"], view["gpu"], view["price_cents_per_hour"]), ("launching", "A6000", 109))
        sv = self.until(view["id"], "ready")
        self.assertEqual([s["status"] for s in sv["steps"]], ["done"] * 7)
        self.assertEqual(sv["step"], 7)
        sid, url = self.mgr.current(ep["id"])
        self.assertEqual(sid, view["id"])
        self.assertRegex(url, r"^http://127\.0\.0\.1:\d+/v1$")
        self.assertEqual(url, "http://127.0.0.1:%d/v1" % sv["local_port"])
        probe = self.probe_done(sv["probe_id"])
        self.assertEqual(probe["status"], "done")
        self.assertTrue(probe["result"]["ok"])
        self.assertIn(("ready", ep["id"]), self.events)

        launches = self.launches()
        self.assertEqual(len(launches), 1)
        body = launches[0]["body"]
        tags = {t["key"]: t["value"] for t in body["tags"]}
        self.assertEqual(set(tags), {"klassify-install", "klassify-serving"})
        self.assertEqual(tags["klassify-serving"], view["id"])
        self.assertRegex(tags["klassify-install"], r"^[0-9a-f]{8}$")
        self.assertEqual(body["image"]["family"], "lambda-stack-24-04")
        self.assertEqual(body["name"], "klassify-Qwen2.5-1.5B-Instruct")
        self.assertEqual(body["ssh_key_names"], ["klassify-" + tags["klassify-install"]])
        self.assertIn("ed25519_private", body["user_data"])
        self.assertEqual(sv["host_key"].split()[0], "ssh-ed25519")
        self.assertIn(sv["host_key"], body["user_data"])

        self.assertIn(sv["instance_id"], self.fakes.instances())
        self.assertEqual((sv["gpu"], sv["gpus"], sv["driver"], sv["compat"], sv["watchdog"]),
                         ("A6000", 1, "580.65.06", False, True))
        self.assertIsNotNone(sv["first_healthy"])
        self.assertIsNotNone(sv["last_heartbeat_at"])
        self.assertEqual(sv["lambda_status"], "active")
        self.assertEqual(sv["steps"][5]["detail"], {"model": REPO, "max_model_len": 32768, "version": "0.34.0",
                                                    "image_digest": DIGEST})
        self.assertEqual(sv["steps"][2]["detail"], {"driver": "580.65.06", "gpus": 1, "gpu_name": "NVIDIA RTX A6000",
                                                    "gpu_mem_mib": 49140, "compat": False})
        self.assertEqual(sv["steps"][3]["detail"]["heartbeat"], True)
        # upload comes before gpu: the gpu step runs the helper the upload put there
        steps = [c["step"] for c in self.fakes.ssh_calls() if c["step"] != "progress"]
        self.assertEqual(steps, ["upload", "gpu", "tunnel", "pull", "watchdog_install", "heartbeat", "download",
                                 "vllm_start", "vllm_info"])
        revision = self.ctx.app.lambda_endpoint(ep["id"])["revision"]
        self.assertEqual(remote_args(self.fakes.step_calls("pull")[0]), [IMAGE])
        self.assertEqual(remote_args(self.fakes.step_calls("watchdog_install")[0]),
                         [sv["instance_id"], self.fakes.lambda_base])
        self.assertEqual(remote_args(self.fakes.step_calls("heartbeat")[0]), ["1", "12", "20"])
        self.assertEqual(remote_args(self.fakes.step_calls("download")[0]),
                         [IMAGE, REPO, revision] + list(DOWNLOAD_EXCLUDE))
        self.assertEqual(remote_args(self.fakes.step_calls("vllm_start")[0]),
                         [IMAGE, REPO, revision, "bfloat16", "32768", "1", "hermes", "-", "0"])

    def test_second_launch_for_the_same_endpoint_is_refused(self):
        ep = self.fakes.endpoint()
        first = self.mgr.launch(ep["id"], **A6000)
        with self.assertRaises(ValueError) as cm:
            self.mgr.launch(ep["id"], **A6000)
        self.assertEqual(str(cm.exception), "serving_live")
        self.until(first["id"], "ready")
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(len(self.ctx.app.servings(ep["id"])), 1)
        self.assertTrue(self.mgr.abort(first["id"]))

        # a double click from two places at once: one launch, the rest refused
        results, gate = [], threading.Barrier(5)

        def click():
            gate.wait()
            try:
                results.append(self.mgr.launch(ep["id"], **A6000)["id"])
            except ValueError as e:
                results.append(str(e))
        threads = [threading.Thread(target=click) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        started = [r for r in results if r != "serving_live"]
        self.assertEqual((len(started), results.count("serving_live")), (1, 4))
        self.until(started[0], "ready")
        self.assertEqual(len(self.launches()), 2)

    def test_no_capacity_fails_step_one(self):
        ep = self.fakes.endpoint()
        self.fakes.edit_lambda(lambda s: s.update(launch_error="capacity"))
        sv = self.launch_to(ep, "failed")
        self.assertEqual(sv["reason"], "no_capacity")
        self.assertIsNone(sv["instance_id"])
        self.assertEqual(sv["steps"][0]["status"], "fail")
        self.assertEqual(self.fakes.instances(), {})
        self.assertIn(("failed", ep["id"], "no_capacity"), self.events)
        self.assertIsNone(self.mgr.current(ep["id"]))
        self.assertFalse(self.mgr.view(sv)["billable"])

    def test_a_new_launch_replaces_a_serving_that_failed_before_its_instance(self):
        ep = self.fakes.endpoint()
        self.fakes.edit_lambda(lambda s: s.update(launch_error="capacity"))
        old = self.launch_to(ep, "failed")
        self.fakes.edit_lambda(lambda s: s.update(launch_error=None))
        with self.assertRaises(ValueError) as cm:  # a launch that never starts keeps the failed serving
            self.mgr.launch(ep["id"], instance_type="gpu_1x_nothing", region="us-west-1")
        self.assertEqual(str(cm.exception), "bad_instance_type")
        self.assertEqual(self.serving(old["id"])["status"], "failed")
        with self.assertRaises(ValueError) as cm:
            self.mgr.launch(ep["id"], instance_type="gpu_1x_nothing", region="us-west-1")
        self.assertEqual(str(cm.exception), "bad_instance_type")  # not serving_live: it is still replaceable
        new = self.mgr.launch(ep["id"], **A10)  # back to the GPU table, another type: not refused as serving_live
        self.assertEqual((self.serving(old["id"])["status"], self.serving(old["id"])["end_reason"]), ("ended", "replaced"))
        sv = self.until(new["id"], "ready")
        self.assertEqual((sv["gpu"], sv["price_cents_per_hour"]), ("A10", 129))

    def test_launch_refuses_without_what_it_needs(self):
        ep = self.fakes.endpoint()
        with self.assertRaises(LookupError):
            self.mgr.launch("ep_00000000", **A6000)
        api = self.ctx.app.create_endpoint("api", "openai_compatible", "http://127.0.0.1:9/v1", "m")
        with self.assertRaises(ValueError) as cm:
            self.mgr.launch(api["id"], **A6000)
        self.assertEqual(str(cm.exception), "not_lambda")
        self.ctx.secrets.set("endpoint:" + ep["id"], None)
        with self.assertRaises(ValueError) as cm:
            self.mgr.launch(ep["id"], **A6000)
        self.assertEqual(str(cm.exception), "vllm_key_missing")
        self.ctx.secrets.set("endpoint:" + ep["id"], VLLM_KEY)
        self.ctx.secrets.set("lambda", None)
        with self.assertRaises(ValueError) as cm:
            self.mgr.launch(ep["id"], **A6000)
        self.assertEqual(str(cm.exception), "lambda_key_missing")
        self.assertEqual(self.fakes.lambda_calls(), [])
        self.assertEqual(self.ctx.app.servings(), [])

    def test_old_driver(self):
        ep = self.fakes.endpoint()
        gpu = "driver=%s\ngpus=1\ngpu_name=NVIDIA RTX A6000\ngpu_mem_mib=49140\n"
        for driver, compat in (("580.65.06", False), ("570.86.15", True)):
            with self.subTest(driver=driver):
                self.fakes.set_step("gpu", out=gpu % driver)
                sv = self.launch_to(ep, "ready")
                self.assertEqual((sv["driver"], sv["compat"]), (driver, compat))
                self.assertEqual(remote_args(self.fakes.step_calls("vllm_start")[-1])[-1], "1" if compat else "0")
                self.assertTrue(self.mgr.abort(sv["id"]))
        self.fakes.set_step("gpu", out=gpu % "525.0")
        sv = self.launch_to(ep, "failed")
        self.assertEqual(sv["reason"], "driver_too_old")
        self.assertEqual(sv["steps"][2]["status"], "fail")
        self.assertEqual(sv["steps"][2]["detail"]["driver"], "525.0")
        self.assertIn(sv["instance_id"], self.fakes.instances())  # still on: the user retries or terminates
        self.assertTrue(self.mgr.view(sv)["billable"])
        self.assertEqual(len(self.fakes.step_calls("pull")), 2)  # the failed one never got to step 4


class KeyTest(ManagerTestBase):
    def assert_nowhere(self, secret):
        """Not in an ssh argv, a Lambda request body or path (the Lambda key is the Authorization header there), a
        serving row or a view."""
        for call in self.fakes.ssh_calls():
            self.assertNotIn(secret, json.dumps(call["argv"]))
        self.assertNotIn(secret, json.dumps([[c["path"], c["body"]] for c in self.fakes.lambda_calls()]))
        self.assertNotIn(secret, json.dumps(self.ctx.app.servings()))
        for row in self.ctx.app.servings():
            self.assertNotIn(secret, json.dumps(self.mgr.view(row)))

    def test_hf_token_only_on_stdin_and_cleared(self):
        self.fakes.set_vllm(model="test/private")
        ep = self.fakes.endpoint("test/private")
        self.assertTrue(self.ctx.app.lambda_endpoint(ep["id"])["token_needed"])
        sv = self.launch_to(ep, "ready")
        downloads = self.fakes.step_calls("download")
        self.assertEqual(len(downloads), 1)
        self.assertEqual(downloads[0]["stdin_sha256"], sha(HF_TOKEN + "\n"))
        detail = sv["steps"][4]["detail"]
        self.assertTrue(detail["token_cleared"])
        self.assertTrue(detail["token_sent"])
        self.assertEqual(detail["weights"], 1)  # L5: the .safetensors files the helper found in the snapshot
        self.assert_nowhere(HF_TOKEN)
        self.assertTrue(self.mgr.abort(sv["id"]))

        self.fakes.set_vllm(model=REPO)
        public = self.fakes.endpoint()
        self.assertFalse(self.ctx.app.lambda_endpoint(public["id"])["token_needed"])
        sv = self.launch_to(public, "ready")
        self.assertEqual(self.fakes.step_calls("download")[-1]["stdin_sha256"], sha("\n"))
        self.assertFalse(sv["steps"][4]["detail"]["token_sent"])
        self.assert_nowhere(HF_TOKEN)

    def test_token_left_fails_step_five(self):
        self.fakes.set_step("download", out="token_left=1\n", code=3)
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep, "failed")
        self.assertEqual(sv["reason"], "token_left")
        self.assertEqual([s["status"] for s in sv["steps"]], ["done"] * 4 + ["fail", "wait", "wait"])
        self.assertIn(("failed", ep["id"], "token_left"), self.events)
        self.assertEqual(self.fakes.step_calls("vllm_start"), [])

    def test_vllm_key_on_stdin_and_sent_to_the_server(self):
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep, "ready")
        self.probe_done(sv["probe_id"])
        starts = self.fakes.step_calls("vllm_start")
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["stdin_sha256"], sha(VLLM_KEY + "\n"))
        self.assertEqual(self.fakes.step_calls("watchdog_install")[0]["stdin_sha256"], sha(LAMBDA_KEY + "\n"))
        chats = [c for c in self.fakes.vllm_calls() if c["path"] == "/v1/chat/completions"]
        self.assertTrue(chats)
        self.assertEqual({c["auth"] for c in chats}, {"Bearer " + VLLM_KEY})
        for secret in (VLLM_KEY, LAMBDA_KEY):
            self.assert_nowhere(secret)
        self.assertTrue(all(c["auth"] == "Bearer " + LAMBDA_KEY for c in self.fakes.lambda_calls()))

    def test_view_has_no_ip_or_secret(self):
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep, "ready")
        self.assertTrue(sv["ip"].startswith("203.0.113."))  # the row keeps it for ssh; no view does
        view = self.mgr.view(self.serving(sv["id"]))
        self.assertEqual(set(view), VIEW_FIELDS)
        text = json.dumps(view)
        for bad in ("203.0.113.", LAMBDA_KEY, HF_TOKEN, VLLM_KEY, "jupyter", "ssh-ed25519", "known_hosts"):
            self.assertNotIn(bad, text)
        total = self.ctx.app.lambda_endpoint(ep["id"])["download_bytes"]
        self.assertEqual((view["repo"], view["state"], view["billable"], view["download"], view["log_tail"]),
                         (REPO, "ready", True, {"bytes": total, "total": total}, None))
        self.assertGreaterEqual(view["spent_cents"], 0.0)


class RetryAbortTest(ManagerTestBase):
    def test_failed_step_retries_from_that_step(self):
        self.fakes.set_step("download", seconds=0.5)  # time to read the instance's IP before step 6
        self.fakes.set_step("vllm_start", code=1, err="docker: boom\n")
        ep = self.fakes.endpoint()
        view = self.mgr.launch(ep["id"], **A6000)
        ip = self.fakes.wait(lambda: self.serving(view["id"])["ip"])
        shaped = "sk-" + "a" * 40
        self.fakes.set_step("vllm_log", out="Traceback: key %s at %s, %s\nCUDA error\n" % (VLLM_KEY, ip, shaped))
        sv = self.until(view["id"], "failed")
        self.assertEqual((sv["reason"], sv["step"]), ("vllm_failed", 6))
        self.assertEqual(sv["steps"][5]["status"], "fail")
        log = self.mgr.view(sv)["log_tail"]
        self.assertIn("CUDA error", log)
        self.assertIn("[key]", log)
        for bad in (VLLM_KEY, ip, shaped):
            self.assertNotIn(bad, log)
        self.assertNotIn(ip, json.dumps(self.mgr.view(sv)))
        self.assertIn(("failed", ep["id"], "vllm_failed"), self.events)

        self.fakes.clear_step("vllm_start")
        view = self.mgr.retry(sv["id"])
        self.assertEqual((view["state"], view["step"], view["reason"], view["log_tail"]), ("starting", 6, None, None))
        with self.assertRaises(ValueError) as cm:  # a second retry while the first runs
            self.mgr.retry(sv["id"])
        self.assertEqual(str(cm.exception), "not_failed")
        sv = self.until(sv["id"], "ready")
        self.assertEqual([s["status"] for s in sv["steps"]], ["done"] * 7)
        self.assertEqual(len(self.launches()), 1)
        for step, count in (("upload", 1), ("gpu", 1), ("pull", 1), ("download", 1), ("vllm_start", 2)):
            self.assertEqual(len(self.fakes.step_calls(step)), count, step)
        self.assertEqual([e[0] for e in self.events], ["failed", "ready"])
        self.assertEqual(self.mgr.current(ep["id"])[0], sv["id"])

    def test_retry_refuses_what_did_not_fail(self):
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep, "ready")
        with self.assertRaises(ValueError) as cm:
            self.mgr.retry(sv["id"])
        self.assertEqual(str(cm.exception), "not_failed")
        with self.assertRaises(LookupError):
            self.mgr.retry("sv_00000000")

    def test_abort_terminates(self):
        # the user's 중단 (pre-flight F1: abort(); stop() is the engine's shutdown and never terminates)
        self.fakes.set_step("download", seconds=1.0)
        ep = self.fakes.endpoint()
        view = self.mgr.launch(ep["id"], **A6000)
        sv = self.until(view["id"], "downloading")
        known_hosts = os.path.join(self.fakes.data_dir, "lambda", "known_hosts", sv["id"])
        self.assertTrue(os.path.exists(known_hosts))
        self.assertTrue(self.mgr.abort(sv["id"]))
        row = self.serving(sv["id"])
        self.assertEqual((row["status"], row["end_reason"]), ("ended", "stopped"))
        self.assertIsNotNone(row["ended_at"])
        self.assertEqual(self.fakes.instances(), {})
        terminates = [c for c in self.fakes.lambda_calls() if c["path"] == "/instance-operations/terminate"]
        self.assertEqual([c["body"]["instance_ids"] for c in terminates], [[sv["instance_id"]]])
        self.assertIsNone(self.mgr.current(ep["id"]))
        self.assertFalse(os.path.exists(known_hosts))
        self.worker_gone(sv["id"])  # the download ends in the fake; the worker writes nothing after the abort
        row = self.serving(sv["id"])
        self.assertEqual(row["status"], "ended")
        self.assertEqual(self.fakes.step_calls("vllm_start"), [])
        self.assertFalse(self.mgr.view(row)["billable"])
        self.assertEqual([e for e in self.events if e[0] == "failed"], [])

    def test_stop_closes_tunnels_and_never_terminates(self):
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep, "ready")
        self.probe_done(sv["probe_id"])
        self.mgr.stop()
        self.assertIn(sv["instance_id"], self.fakes.instances())
        self.assertEqual(self.serving(sv["id"])["status"], "ready")
        with self.assertRaises(OSError):  # the tunnel's ssh is gone, and the port with it
            socket.create_connection(("127.0.0.1", sv["local_port"]), timeout=1).close()
        self.assertEqual([c for c in self.fakes.lambda_calls() if c["path"] == "/instance-operations/terminate"], [])


class CheckTest(ManagerTestBase):
    def test_batch_purpose_runs_quick_probe(self):
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep, "ready", purpose="batch")
        self.assertIsNone(self.ctx.app.latest_probe(ep["id"]))
        self.assertIsNone(sv["probe_id"])
        detail = sv["steps"][6]["detail"]
        self.assertTrue(detail["quick"]["ok"])
        self.assertEqual(detail["regressions"], [])
        self.assertEqual([c["n"] for c in detail["quick"]["checks"]], [1, 2, 3])
        self.assertIn(("ready", ep["id"]), self.events)
        self.assertTrue(self.mgr.abort(sv["id"]))

        full = self.ctx.app.add_probe(ep["id"], "probe-1")
        self.ctx.app.update_probe(full["id"], status="done", result=FULL_PASS)
        self.fakes.set_vllm(behaves_as="fake-reject")  # check 1 now fails, where the last full probe passed it
        sv = self.launch_to(ep, "failed", purpose="batch")
        self.assertEqual(sv["reason"], "probe_failed")
        self.assertEqual(sv["steps"][6]["status"], "fail")
        self.assertEqual(sv["steps"][6]["detail"]["regressions"], [1])
        self.assertEqual(self.ctx.app.latest_probe(ep["id"])["id"], full["id"])  # no probe row of its own
        self.assertIsNone(self.mgr.current(ep["id"]))
        self.assertIn(("failed", ep["id"], "probe_failed"), self.events)

    def test_probe_of_a_lambda_endpoint_needs_a_ready_serving(self):
        ep = self.fakes.endpoint()
        probe = self.ctx.probes.start(ep["id"])
        got = self.probe_done(probe["id"])
        self.assertEqual((got["status"], got["result"]), ("error", {"error": "lambda_not_ready"}))

    def test_download_progress_shows_in_the_view(self):
        self.fakes.set_step("download", seconds=1.0)
        self.fakes.set_step("progress", out="bytes=1234\n")
        ep = self.fakes.endpoint()
        self.mgr.progress_every = 0.1
        view = self.mgr.launch(ep["id"], **A6000)
        total = self.ctx.app.lambda_endpoint(ep["id"])["download_bytes"]
        got = self.fakes.wait(lambda: (lambda v: v["download"] if v["download"] and v["download"]["bytes"] else None)(
            self.mgr.view(self.serving(view["id"]))))
        self.assertEqual(got, {"bytes": 1234, "total": total})
        self.until(view["id"], "ready")


class LaunchFailureTest(ManagerTestBase):
    """The failures a launch can meet before vLLM runs, and what each leaves (R-P4-5 item 6)."""

    def patch(self, obj, name, value):
        old = getattr(obj, name)
        setattr(obj, name, value)
        self.addCleanup(setattr, obj, name, old)

    def test_watchdog_off_keeps_the_lambda_key_off_the_instance(self):
        self.ctx.app.set_lambda_settings({"watchdog": False})
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep, "ready")
        self.assertEqual(self.fakes.step_calls("watchdog_install"), [])
        self.assertEqual(self.fakes.step_calls("heartbeat"), [])
        self.assertNotIn(sha(LAMBDA_KEY + "\n"), [c["stdin_sha256"] for c in self.fakes.ssh_calls()])
        self.assertFalse(sv["watchdog"])
        self.assertEqual(sv["steps"][3]["detail"]["watchdog"], False)
        self.assertIsNone(sv["last_heartbeat_at"])

    def test_a_failed_first_heartbeat_is_recorded(self):
        self.fakes.set_step("heartbeat", code=1, err="disk full\n")
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep, "ready")
        self.assertEqual(sv["steps"][3]["detail"]["heartbeat"], False)  # the monitor's heartbeats take over
        self.assertTrue(sv["watchdog"])
        self.assertIsNone(sv["last_heartbeat_at"])

    def test_boot_stalls_at_the_limit(self):
        self.patch(lambda_manager, "BOOT_LIMIT", 0.5)
        self.fakes.edit_lambda(lambda s: s.update(boot_seconds=600))
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep, "stalled")
        self.assertEqual((sv["reason"], sv["step"]), ("stalled", 2))
        self.assertEqual(sv["steps"][1]["status"], "fail")
        self.assertIn(("failed", ep["id"], "stalled"), self.events)
        self.assertIn(sv["instance_id"], self.fakes.instances())  # it still bills: the user terminates it
        self.assertTrue(self.mgr.view(sv)["billable"])

    def test_gone_at_boot_is_not_billable(self):
        self.fakes.edit_lambda(lambda s: s.update(boot_seconds=600))
        ep = self.fakes.endpoint()
        view = self.mgr.launch(ep["id"], **A6000)
        sv = self.until(view["id"], "booting")
        iid = self.fakes.wait(lambda: self.serving(view["id"])["instance_id"])
        self.fakes.edit_lambda(lambda s: s["instances"][iid].update(forced_status="terminated"))
        sv = self.until(view["id"], "failed")
        self.assertEqual((sv["reason"], sv["step"], sv["lambda_status"]), ("gone", 2, "terminated"))
        self.assertFalse(self.mgr.view(sv)["billable"])
        self.assertIn(("failed", ep["id"], "gone"), self.events)

    def test_a_boot_retry_gets_its_own_deadline(self):
        self.patch(lambda_manager, "BOOT_LIMIT", 1.0)
        self.fakes.edit_lambda(lambda s: s.update(boot_seconds=600))
        ep = self.fakes.endpoint()
        view = self.mgr.launch(ep["id"], **A6000)
        self.until(view["id"], "booting")
        self.fakes.edit_lambda(lambda s: s.update(key="fake-lambda-key-" + "9999"))  # the next poll is refused
        sv = self.until(view["id"], "failed")
        self.assertEqual((sv["reason"], sv["step"]), ("key_rejected", 2))
        self.fakes.edit_lambda(lambda s: s.update(key=LAMBDA_KEY))
        time.sleep(1.2)  # longer than BOOT_LIMIT since the launch
        self.mgr.retry(sv["id"])
        time.sleep(0.5)
        self.assertEqual(self.serving(sv["id"])["status"], "booting")  # measured from the retry, not the launch
        self.fakes.edit_lambda(lambda s: s.update(boot_seconds=0))
        self.until(sv["id"], "ready")

    def test_host_key_mismatch_at_step_three(self):
        self.fakes.edit_ssh(lambda st: st.update(host_key_mismatch=True))
        ep = self.fakes.endpoint()
        started = time.monotonic()
        sv = self.launch_to(ep, "failed")
        self.assertLess(time.monotonic() - started, 10)  # at once: no waiting out SSH_WAIT
        self.assertEqual((sv["reason"], sv["step"]), ("host_key_mismatch", 3))
        self.assertEqual(self.fakes.step_calls("gpu"), [])

    def test_remote_step_failures(self):
        ep = self.fakes.endpoint()
        for step, out, reason, n in (("pull", "", "pull_failed", 4), ("watchdog_install", "", "watchdog_failed", 4),
                                     ("download", "token_cleared=1\n", "download_failed", 5)):
            with self.subTest(step=step):
                self.fakes.set_step(step, out=out, err="boom\n", code=1)
                sv = self.launch_to(ep, "failed")
                self.assertEqual((sv["reason"], sv["step"]), (reason, n))
                self.assertEqual(sv["steps"][n - 1]["status"], "fail")
                self.assertEqual(sv["steps"][n - 1]["detail"]["error"], "boom")
                self.assertIn(("failed", ep["id"], reason), self.events)
                self.fakes.clear_step(step)
                self.assertTrue(self.mgr.abort(sv["id"]))

    def test_a_download_that_leaves_no_weights_fails_step_5(self):  # L5: not on to a vLLM that cannot find them
        ep = self.fakes.endpoint()
        self.fakes.set_step("download", out="token_cleared=1\nweights=0\n",
                            err="download: the snapshot holds no .safetensors weights\n", code=4)
        sv = self.launch_to(ep, "failed")
        self.assertEqual((sv["reason"], sv["step"]), ("download_failed", 5))
        detail = sv["steps"][4]["detail"]
        self.assertEqual(detail["weights"], 0)
        self.assertEqual(detail["error"], "download: the snapshot holds no .safetensors weights")
        self.assertEqual(self.fakes.step_calls("vllm_start"), [])
        self.assertIn(("failed", ep["id"], "download_failed"), self.events)
        self.assertTrue(self.mgr.abort(sv["id"]))

    def test_a_private_repository_without_the_token_is_refused_before_billing(self):
        self.fakes.set_vllm(model="test/private")
        ep = self.fakes.endpoint("test/private")
        self.ctx.secrets.set("huggingface", None)
        seen = len(self.fakes.lambda_calls())
        with self.assertRaises(ValueError) as cm:
            self.mgr.launch(ep["id"], **A6000)
        self.assertEqual(str(cm.exception), "hf_token_missing")
        self.assertEqual(len(self.fakes.lambda_calls()), seen)
        self.assertEqual(self.ctx.app.servings(), [])

    def test_an_unexpected_error_fails_the_step(self):
        ep = self.fakes.endpoint()
        real = self.ctx.app.update_serving
        broke = []

        def update_serving(serving_id, **fields):
            steps = fields.get("steps")
            if not broke and steps and steps[1]["status"] == "done" and "status" not in fields:
                broke.append(True)
                raise RuntimeError("disk I/O error")  # the write after step 2, outside the step's own handler
            return real(serving_id, **fields)
        self.ctx.app.update_serving = update_serving
        logged = io.StringIO()
        with contextlib.redirect_stderr(logged):  # the manager logs the trace: kept out of the test output
            sv = self.launch_to(ep, "failed")
        self.assertIn("disk I/O error", logged.getvalue())
        self.assertEqual((sv["reason"], sv["step"]), ("error", 2))
        self.assertIn(("failed", ep["id"], "error"), self.events)
        self.mgr.retry(sv["id"])
        self.until(sv["id"], "ready")


class ShutdownTest(ManagerTestBase):
    def test_a_launch_that_overlaps_stop_starts_nothing(self):
        self.fakes.edit_lambda(lambda s: s["delays"].update({"/instance-types": 1.0}))
        ep = self.fakes.endpoint()
        result = []

        def launch():
            try:
                result.append(self.mgr.launch(ep["id"], **A6000))
            except ValueError as e:
                result.append(str(e))
        t = threading.Thread(target=launch)
        t.start()
        time.sleep(0.3)  # launch() is reading the instance types
        self.mgr.stop()
        t.join(10)
        self.assertEqual(result, ["stopping"])
        self.assertEqual(self.launches(), [])
        self.assertEqual([s["status"] for s in self.ctx.app.servings()], ["ended"])
        self.assertFalse(any(t.name.startswith("lambda-serving-") and t.is_alive() for t in threading.enumerate()))
        with self.assertRaises(ValueError) as cm:
            self.mgr.launch(ep["id"], **A6000)
        self.assertEqual(str(cm.exception), "stopping")

    def test_retry_after_stop_is_refused(self):
        self.fakes.set_step("vllm_start", code=1, err="boom\n")
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep, "failed")
        self.mgr.stop()
        with self.assertRaises(ValueError) as cm:
            self.mgr.retry(sv["id"])
        self.assertEqual(str(cm.exception), "stopping")
        self.assertEqual(self.serving(sv["id"])["status"], "failed")

    def test_stop_ends_the_ssh_children(self):
        self.fakes.set_step("download", seconds=30)
        ep = self.fakes.endpoint()
        view = self.mgr.launch(ep["id"], **A6000)
        self.until(view["id"], "downloading")
        time.sleep(0.3)  # the download's ssh runs
        started = time.monotonic()
        self.mgr.stop()
        self.assertLess(time.monotonic() - started, 4)
        self.fakes.wait(lambda: not any(t.name == "lambda-download-" + view["id"] and t.is_alive()
                                        for t in threading.enumerate()), timeout=3)
        self.worker_gone(view["id"])
        row = self.serving(view["id"])
        self.assertEqual((row["status"], row["steps"][4]["status"]), ("downloading", "run"))  # nothing written after stop
        self.assertIn(row["instance_id"], self.fakes.instances())


class ReservationTest(ManagerTestBase):
    """M2: a demand that found a launch reserved answered "preparing", so the launch's refusal before it wrote its row
    must reach that demand's batch as on_failed; otherwise it waits, holding the queue, for a callback that never comes."""

    def reserved_launch(self, ep, **kw):
        self.fakes.edit_lambda(lambda s: s["delays"].update({"/instance-types": 0.8}))  # read after the reservation
        result = []

        def launch():
            try:
                result.append(self.mgr.launch(ep["id"], **kw))
            except (ValueError, LookupError) as e:
                result.append(str(e))
        t = threading.Thread(target=launch)
        t.start()
        self.addCleanup(t.join, 10)
        self.fakes.wait(lambda: self.mgr._by_endpoint.get(ep["id"], "") is None)
        return t, result

    def test_a_refused_launch_tells_the_demand_that_waited_on_its_reservation(self):
        ep = self.fakes.endpoint()
        t, result = self.reserved_launch(ep, instance_type="gpu_1x_nonexistent", region="us-west-1")
        self.assertEqual(self.mgr.demand(ep["id"]), ("preparing", None))
        self.assertTrue(self.mgr.launching(ep["id"]))
        t.join(10)
        self.assertEqual(result, ["bad_instance_type"])
        self.assertEqual(self.events, [("failed", ep["id"], "bad_instance_type")])
        self.assertNotIn(ep["id"], self.mgr._by_endpoint)
        self.assertFalse(self.mgr.launching(ep["id"]))

    def test_lambda_failing_under_the_reservation_tells_it_too(self):
        ep = self.fakes.endpoint()
        t, result = self.reserved_launch(ep, **A6000)
        self.assertEqual(self.mgr.demand(ep["id"]), ("preparing", None))
        self.fakes.edit_lambda(lambda s: s.update(key="fake-lambda-key-" + "0009"))  # the types read in flight is refused
        t.join(10)
        self.assertEqual(result, ["key_rejected"])
        self.assertEqual(self.events, [("failed", ep["id"], "key_rejected")])

    def test_a_replaced_failed_serving_comes_back_and_the_demand_hears(self):
        self.fakes.edit_lambda(lambda s: s.update(launch_error="capacity"))
        ep = self.fakes.endpoint()
        old = self.launch_to(ep, "failed")  # no stock at step 1: failed with no instance, replaced by the next launch
        self.fakes.edit_lambda(lambda s: s.update(launch_error=None))
        self.events.clear()
        t, result = self.reserved_launch(ep, instance_type="gpu_1x_nonexistent", region="us-west-1")
        self.assertEqual(self.mgr.demand(ep["id"]), ("preparing", None))
        t.join(10)
        self.assertEqual(result, ["bad_instance_type"])
        self.assertEqual(self.events, [("failed", ep["id"], "bad_instance_type")])
        self.assertEqual(self.mgr._by_endpoint[ep["id"]], old["id"])  # back as it was
        self.assertEqual(self.serving(old["id"])["status"], "failed")

    def test_a_launch_after_stop_fires_nothing(self):
        ep = self.fakes.endpoint()
        t, result = self.reserved_launch(ep, **A6000)
        self.mgr.stop()
        t.join(10)
        self.assertEqual(result, ["stopping"])
        self.assertEqual(self.events, [])

class CostTest(unittest.TestCase):
    def test_cost(self):
        t0 = "2026-12-18T01:00:00.000000Z"
        self.assertEqual(cost_cents(109, t0, "2026-12-18T01:02:05.000000Z"), 109 * 3 / 60)
        self.assertEqual(cost_cents(109, t0, "2026-12-18T01:30:00.000000Z"), 54.5)
        self.assertEqual(cost_cents(129, t0, "2026-12-18T01:30:00Z"), 64.5)
        self.assertEqual(cost_cents(109, None, t0), 0.0)
        self.assertEqual(cost_cents(109, t0, "2026-12-18T00:59:00.000000Z"), 0.0)
        self.assertEqual(cost_cents(109, t0, t0), 0.0)
        self.assertEqual(cost_cents(109, "2026-12-18T10:00:00+09:00", "2026-12-18T01:00:30Z"), 109 / 60)

    def test_constants(self):
        self.assertEqual(STEP_NAMES, ("launch", "boot", "ssh", "prepare", "download", "vllm", "check"))
        self.assertEqual((lambda_manager.VLLM_VERSION, lambda_manager.IMAGE_FAMILY), ("0.34.0", "lambda-stack-24-04"))
        self.assertEqual(IMAGE, "vllm/vllm-openai@" + DIGEST)
        self.assertEqual((lambda_manager.BOOT_POLL, lambda_manager.BOOT_LIMIT, lambda_manager.SSH_WAIT,
                          lambda_manager.HEALTH_LIMIT, lambda_manager.DRIVER_COMPAT, lambda_manager.DRIVER_MIN),
                         (10.0, 900.0, 180.0, 1200.0, 580, 535))
        self.assertEqual((lambda_manager.CRASH_EVERY, lambda_manager.CRASH_RESTARTS), (30.0, 3))

    def test_the_image_is_built_on_a_cuda_that_lambdas_driver_runs(self):  # L1, R-P4-22
        """v0.35.0 is built on CUDA 13.2, which needs R595; Lambda's image ships R580. v0.34.0 is built on CUDA 13.0.2,
        which R580 runs natively: compat below R580, nothing below R535. A bump must change IMAGE_CUDA with them."""
        self.assertEqual(IMAGE, "vllm/vllm-openai@sha256:20fdb089454afbb324efa4110a2c025ff7b27cc1a086e07aa580b18df8ad1ce1")
        self.assertEqual(lambda_manager.VLLM_VERSION, "0.34.0")
        self.assertEqual(lambda_manager.IMAGE_CUDA, (13, 0))
        self.assertEqual((lambda_manager.DRIVER_COMPAT, lambda_manager.DRIVER_MIN), (580, 535))


if __name__ == "__main__":
    unittest.main()
