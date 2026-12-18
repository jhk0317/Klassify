"""The live Lambda test's body and its cleanup (phase 4, Task 19), against the fakes: whatever goes wrong in
tests.lambda_live.run_live, every instance of this install ends terminated, and the cleanup itself never raises.

tests/lambda_fakes.py gives the fake Lambda API, Hugging Face Hub and ssh. Nothing here writes the record (the live
test alone does) or reaches a network.
"""
import contextlib
import io
import json
import os
import signal
import tempfile
import threading
import time
import unittest
from unittest import mock

from klass_app import lambda_manager
from klass_app.lambda_api import LambdaClient, LambdaError
from klass_app.appstore import AppStore
from klass_app.server import Context
from tests import lambda_live
from tests.lambda_fakes import HF_TOKEN, LAMBDA_KEY, VLLM_KEY, LambdaFakes

FAST = {"interval": 0.05, "boot_poll": 0.05}
INSTALL = "abcd1234"


class CleanupBase(unittest.TestCase):
    boot_seconds = 0.2

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="klass-live-cleanup-")
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.fakes = LambdaFakes(self.tmp, boot_seconds=self.boot_seconds)
        self.addCleanup(self.fakes.close)
        self.client = LambdaClient(LAMBDA_KEY)

    def watchdog_hours(self):
        """The Lambda watchdog setting the run left in its data folder."""
        app = AppStore(os.path.join(self.tmp, "live", "data", "app.db"))
        try:
            return app.lambda_settings()["watchdog_hours"]
        finally:
            app.close()

    def launch(self, tags):
        return self.client.launch(region="us-west-1", instance_type="gpu_1x_a6000", ssh_key_name="k", name="n",
                                  tags=tags, user_data="")

    def run_live(self, **kw):
        args = dict(deadline=120, client_factory=LambdaClient, manager_kwargs=FAST, poll=0.05, cleanup_wait=5)
        args.update(kw)
        return lambda_live.run_live(os.path.join(self.tmp, "live"), LAMBDA_KEY, **args)


class RunLiveCleanupTest(CleanupBase):
    def test_a_run_against_the_fakes_passes_and_terminates(self):
        """The body itself works: launch, probe, a batch, the reattach, and the instance ends terminated."""
        out = self.run_live(hf_token=HF_TOKEN, gated_repo="meta-llama/Llama-3.1-8B-Instruct")
        self.assertEqual(self.fakes.instances(), {})
        self.assertEqual(out["terminated"], [out["instance_id"]])
        self.assertTrue(out["probe"]["ok"])
        self.assertEqual(out["batch"]["failures"], 0)
        self.assertEqual(out["batch"]["rows"], 6)
        self.assertGreater(out["batch"]["runs"], 6)
        self.assertEqual(out["servings"], 1)
        self.assertIs(out["reattached"], True)
        self.assertIs(out["tag_listed"], True)
        self.assertEqual(out["vllm_key_log_matches"], 0)
        calls = self.fakes.step_calls("log_key_count")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["stdin_len"], 33)  # the 32-character key and a newline, by stdin
        self.assertTrue(all(c["stdin_sha256"] for c in calls))
        self.assertEqual(self.watchdog_hours(), 6)
        self.assertIs(out["gated_download"]["token_cleared"], True)
        self.assertEqual(out["gated_download"]["weights"], 1)  # L5: the weights landed, not only the token went
        self.assertEqual(len(self.fakes.step_calls("vllm_start")), 1)
        self.assertEqual((out["gpu"], out["instance_type"], out["region"]), ("A6000", "gpu_1x_a6000", "us-west-1"))
        text = repr(out)
        for secret in (LAMBDA_KEY, HF_TOKEN, VLLM_KEY, "203.0.113."):
            self.assertNotIn(secret, text)

    def test_cleanup_terminates_after_a_failure_mid_run(self):
        self.fakes.set_step("vllm_start", code=1, err="boom")  # step 6 of 7 fails
        with self.assertRaises(lambda_live.LiveFailure) as caught:
            self.run_live()
        self.assertIn("vllm", str(caught.exception))
        self.assertEqual(len([c for c in self.fakes.lambda_calls() if c["path"] == "/instance-operations/launch"]), 1)
        self.assertEqual(self.fakes.instances(), {})

    def test_deadline_aborts_and_cleans_up(self):
        self.fakes.edit_lambda(lambda s: s.update(boot_seconds=120))  # the instance stays booting
        started = time.monotonic()
        with self.assertRaises(lambda_live.DeadlineExceeded):
            self.run_live(deadline=6)
        self.assertLess(time.monotonic() - started, 60)
        self.assertEqual(len([c for c in self.fakes.lambda_calls() if c["path"] == "/instance-operations/launch"]), 1)
        self.assertEqual(self.fakes.instances(), {})


class RunLiveMoreTest(CleanupBase):
    def test_the_key_count_is_an_int_or_none(self):
        self.fakes.set_step("log_key_count", out="3\n")
        self.assertEqual(self.run_live()["vllm_key_log_matches"], 3)
        self.fakes.set_step("log_key_count", out="", code=3, err="no container")
        self.assertIsNone(self.run_live()["vllm_key_log_matches"])

    def test_a_failed_run_records_codes_and_numbers_from_every_serving(self):
        self.fakes.set_step("vllm_start", code=1, err="boom 203.0.113.9")
        record_dir = os.path.join(self.tmp, "record")
        with self.assertRaises(lambda_live.LiveFailure):
            self.run_live(record_dir=record_dir)
        files = [f for f in os.listdir(record_dir) if f.endswith(".json")]  # the log tail is beside it (L4)
        self.assertEqual(len(files), 1)
        with open(os.path.join(record_dir, files[0]), encoding="utf-8") as f:
            text = f.read()
        rec = json.loads(text)
        self.assertEqual(rec["outcome"], "fail: LiveFailure")
        self.assertEqual(rec["failure_code"], "vllm_failed")
        row = rec["serving_rows"][0]
        self.assertEqual((row["status"], row["step"], row["step_name"], row["reason"]),
                         ("failed", 6, "vllm", "vllm_failed"))
        self.assertEqual(row["gpus"], 1)
        self.assertEqual(row["driver"], "580.65.06")
        self.assertEqual([s["name"] for s in row["steps"] if s["status"] == "done"],
                         ["launch", "boot", "ssh", "prepare", "download"])
        self.assertTrue(all(s["seconds"] is not None for s in row["steps"] if s["status"] == "done"))
        for bad in ("203.0.113.", "fake-instance", "boom", LAMBDA_KEY, "ssh-ed25519"):
            self.assertNotIn(bad, text)

    def test_an_interrupt_inside_close_still_terminates(self):
        real = Context.close

        def close(ctx):
            real(ctx)
            raise KeyboardInterrupt

        with mock.patch.object(Context, "close", close):
            with self.assertRaises(KeyboardInterrupt):
                self.run_live()
        self.assertEqual(self.fakes.instances(), {})

    def test_a_launch_still_in_flight_is_found_by_its_tag(self):
        self.fakes.edit_lambda(lambda s: s["delays"].update({"/instance-operations/launch": 6}))
        old = lambda_manager.JOIN_WAIT
        lambda_manager.JOIN_WAIT = 0.2
        self.addCleanup(setattr, lambda_manager, "JOIN_WAIT", old)
        with self.assertRaises(lambda_live.DeadlineExceeded):
            self.run_live(deadline=4, inflight_wait=30)
        self.assertEqual(len([c for c in self.fakes.lambda_calls() if c["path"] == "/instance-operations/launch"]), 1)
        self.assertEqual(self.fakes.instances(), {})

    def test_a_run_whose_reattach_fails_fails_fast(self):
        """The instance stops answering the pinned way as the engine reopens: the real _reattached raises at once."""
        real_open, calls = lambda_live._open, []

        def reopen(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                self.fakes.edit_ssh(lambda st: st.update(host_key_mismatch=True))
            return real_open(*args, **kwargs)

        started = time.monotonic()
        with mock.patch.object(lambda_live, "_open", reopen):
            with self.assertRaises(lambda_live.LiveFailure) as caught:
                self.run_live(deadline=120)
        self.assertEqual(caught.exception.code, "host_key_mismatch")
        self.assertLess(time.monotonic() - started, 40)
        self.assertEqual(self.fakes.instances(), {})

    def test_sigterm_during_cleanup_does_not_cut_it_short(self):
        self.fakes.set_step("vllm_start", code=1, err="boom")
        real = lambda_live.cleanup

        def cleanup(*args, **kwargs):
            os.kill(os.getpid(), signal.SIGTERM)  # a second signal while the cleanup runs
            os.kill(os.getpid(), signal.SIGHUP)
            return real(*args, **kwargs)

        restore = lambda_live.exit_on_signals()
        self.addCleanup(restore)
        with mock.patch.object(lambda_live, "cleanup", cleanup):
            with self.assertRaises(lambda_live.LiveFailure):  # not SystemExit
                self.run_live()
        self.assertEqual(self.fakes.instances(), {})


class SignalTest(unittest.TestCase):
    def test_the_key_count_script_never_puts_the_key_in_an_external_command(self):
        script = lambda_live.KEY_COUNT
        self.assertNotIn('grep -cF -- "$k"', script)
        self.assertIn('grep -cFf <(printf', script)  # the pattern comes from a builtin through a descriptor
        self.assertNotIn("$k", script.replace("<(printf '%s\\n' \"$k\")", ""))
        self.assertNotIn("--", script.split("grep", 1)[1].split("|")[0])

    def test_the_models_check_ignores_system_proxies(self):
        import threading
        from http.server import BaseHTTPRequestHandler
        from klass_app.server import LocalServer

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200 if self.headers.get("Authorization") == "Bearer k" else 401)
                self.send_header("Content-Length", "0")
                self.end_headers()
        server = LocalServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = "http://127.0.0.1:%d/v1" % server.server_address[1]
        proxy = {"HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9"}
        with mock.patch.dict(os.environ, proxy):
            os.environ.pop("NO_PROXY", None)
            os.environ.pop("no_proxy", None)
            self.assertIs(lambda_live._models_answer(url, "k"), True)
            self.assertIs(lambda_live._models_answer(url, "wrong"), False)

    def test_sigterm_and_sighup_are_ignored_inside_the_shield(self):
        restore = lambda_live.exit_on_signals()
        try:
            with lambda_live.sigint_ignored():
                for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                    os.kill(os.getpid(), sig)
                time.sleep(0.1)  # nothing raised
            with self.assertRaises(SystemExit):  # the handler is back after
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(1)
        finally:
            restore()

    def test_sigterm_and_sighup_raise_system_exit_until_restored(self):
        restore = lambda_live.exit_on_signals()
        try:
            for sig in (signal.SIGTERM, signal.SIGHUP):
                with self.assertRaises(SystemExit):
                    os.kill(os.getpid(), sig)
                    time.sleep(1)
        finally:
            restore()
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)

    def test_sigint_is_ignored_inside_the_shield_and_restored(self):
        before = signal.getsignal(signal.SIGINT)
        with lambda_live.sigint_ignored():
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.1)  # no KeyboardInterrupt
            self.assertEqual(signal.getsignal(signal.SIGINT), signal.SIG_IGN)
        self.assertEqual(signal.getsignal(signal.SIGINT), before)


class ClassifyTest(unittest.TestCase):
    def result(self, status="done", verdict="PASS", error=None):
        return {"status": status, "verdict": verdict, "error": error, "attempts": 1}

    def test_a_parser_miss_is_not_a_connection_error(self):
        out = lambda_live.classify_batch([self.result(verdict="ERROR", error="server_config: parser_miss"),
                                          self.result(verdict="ERROR", error="HTTP 400: bad request"),
                                          self.result()])
        self.assertEqual((out["errors"], out["failures"]), (2, 0))
        self.assertEqual(out["by_class"], {"http_4xx": 1, "parser_miss": 1})

    def test_connection_errors_and_runs_not_done_are_failures(self):
        out = lambda_live.classify_batch([self.result(verdict="ERROR", error="EndpointUnavailable: lambda_not_ready"),
                                          self.result(verdict="ERROR", error="URLError: Connection refused"),
                                          self.result(status="running", verdict=None)])
        self.assertEqual((out["errors"], out["connection_errors"], out["not_done"], out["failures"]), (2, 2, 1, 3))
        self.assertNotIn("refused", json.dumps(out))  # classes and numbers only


class PickTypeTest(unittest.TestCase):
    class Client:
        def __init__(self, types):
            self.types = types

        def instance_types(self):
            return self.types

    def t(self, name, price, regions=("us-west-1",)):
        return {"name": name, "price_cents_per_hour": price, "regions": list(regions)}

    def test_a_missing_price_is_never_the_cheapest(self):
        got = lambda_live.pick_type(self.Client([self.t("gpu_1x_a6000", None), self.t("gpu_1x_a10", 129)]))
        self.assertEqual(got["name"], "gpu_1x_a10")

    def test_no_priced_type_with_stock_is_no_stock(self):
        with self.assertRaises(lambda_live.NoStock):
            lambda_live.pick_type(self.Client([self.t("gpu_1x_a6000", None), self.t("gpu_1x_a10", 129, ())]))


class LogTailTest(CleanupBase):
    """L4: a failed run keeps each serving's step log tail (redacted by the manager) in live-<UTC>-log.txt beside its
    record, for diagnosis, local only; never when a secret value, an address or an instance id of the run is in it."""
    TRACEBACK = "Traceback (most recent call last):\nRuntimeError: CUDA driver version is insufficient for CUDA runtime version"

    def failed_run(self, log_for):
        """A run whose step 6 fails; the container's log is log_for(instance id, address), set as soon as the instance
        is made (long before step 6). Returns (record dir, its files, stderr, instance id, address)."""
        self.fakes.set_step("vllm_start", code=1, err="boom")  # step 6 of 7 fails
        made = {}

        def set_log():
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                for iid, inst in self.fakes.instances().items():
                    made.update(iid=iid, ip=inst["ip"])
                    self.fakes.set_step("vllm_log", out=log_for(iid, inst["ip"]))
                    return
                time.sleep(0.01)

        setter = threading.Thread(target=set_log, daemon=True)
        setter.start()
        record_dir = os.path.join(self.tmp, "record")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(lambda_live.LiveFailure):
            self.run_live(record_dir=record_dir)
        setter.join(30)
        self.assertEqual(len(self.fakes.step_calls("vllm_log")), 1)
        self.assertEqual(self.fakes.instances(), {})
        return record_dir, sorted(os.listdir(record_dir)), err.getvalue(), made["iid"], made["ip"]

    def test_a_failed_run_keeps_its_redacted_log_tail_beside_the_record(self):
        record_dir, files, _, iid, ip = self.failed_run(
            lambda iid, ip: "%s\nwith key %s on %s\n" % (self.TRACEBACK, LAMBDA_KEY, ip))  # the manager hides both
        record = [f for f in files if f.endswith(".json")]
        self.assertEqual(len(record), 1)
        self.assertEqual(files, sorted(record + [record[0][:-len(".json")] + "-log.txt"]))
        with open(os.path.join(record_dir, record[0][:-len(".json")] + "-log.txt"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("step 6 (vllm), vllm_failed", text)
        self.assertIn("CUDA driver version is insufficient", text)
        for bad in (LAMBDA_KEY, HF_TOKEN, VLLM_KEY, ip, "203.0.113.", iid, "fake-instance"):
            self.assertNotIn(bad, text)
        with open(os.path.join(record_dir, record[0]), encoding="utf-8") as f:
            self.assertNotIn("CUDA driver", f.read())  # the record itself stays codes and numbers

    def test_a_log_tail_naming_the_instance_is_not_written(self):
        record_dir, files, err, iid, _ = self.failed_run(
            lambda iid, ip: "%s on %s\n" % (self.TRACEBACK, iid))  # an id the manager does not hide
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].endswith(".json"))
        self.assertIn("the log was not written", err)
        self.assertNotIn(iid, err)

    def test_a_passing_run_writes_no_log(self):
        record_dir = os.path.join(self.tmp, "record")
        self.run_live(record_dir=record_dir)
        files = os.listdir(record_dir)
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].endswith(".json"))


class RecordTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="klass-live-record-")
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.join(tmp.name, "rec")

    def test_the_gated_download_records_the_weights_it_left(self):  # L5
        result = {"outcome": "pass", "gated_download": {"repo": "meta-llama/Llama-3.1-8B-Instruct", "token_cleared": True,
                                                        "token_left": False, "weights": 4, "seconds": 61.2}}
        with open(lambda_live._write_record(self.dir, result, []), encoding="utf-8") as f:
            record = json.load(f)
        self.assertEqual(record["gated_download"], {"token_cleared": True, "token_left": False, "weights": 4,
                                                    "seconds": 61.2})

    def test_each_attempt_has_its_own_file_without_secrets(self):
        result = {"outcome": "pass", "region": "us-west-1", "instance_id": "fake-instance-0011", "ip": "203.0.113.5",
                  "probe": {"ok": True, "status": "done", "passed": 9, "total": 9, "seconds": 3.0},
                  "terminated": ["fake-instance-0011"]}
        a = lambda_live._write_record(self.dir, result, ["s3cret-value"])
        b = lambda_live._write_record(self.dir, result, ["s3cret-value"])
        self.assertNotEqual(a, b)
        self.assertEqual(len(os.listdir(self.dir)), 2)
        with open(a, encoding="utf-8") as f:
            text = f.read()
        for bad in ("fake-instance", "203.0.113.", "s3cret-value"):
            self.assertNotIn(bad, text)
        rec = json.loads(text)
        self.assertEqual((rec["outcome"], rec["region"], rec["terminated"], rec["probe"]["passed"]),
                         ("pass", "us-west-1", 1, 9))

    def test_a_secret_in_the_record_skips_the_write_and_says_so(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            path = lambda_live._write_record(self.dir, {"outcome": "pass", "region": "s3cret-value"}, ["s3cret-value"])
        self.assertIsNone(path)
        self.assertFalse(os.path.exists(self.dir) and os.listdir(self.dir))
        self.assertIn("not written", err.getvalue())
        self.assertNotIn("s3cret-value", err.getvalue())


class CleanupTest(CleanupBase):
    def test_cleanup_finds_tagged_instances_without_ids(self):
        mine = self.launch({"klassify-install": INSTALL, "klassify-serving": "s1"})
        theirs = self.launch({"klassify-install": "ffffffff"})
        untagged = self.launch({})
        done = lambda_live.cleanup(self.client, INSTALL, [], wait=5, poll=0.05)
        self.assertEqual(done, [mine])
        self.assertEqual(set(self.fakes.instances()), {theirs, untagged})

    def test_cleanup_terminates_known_ids_too(self):
        known = self.launch({})
        tagged = self.launch({"klassify-install": INSTALL})
        done = lambda_live.cleanup(self.client, INSTALL, [known], wait=5, poll=0.05)
        self.assertEqual(sorted(done), sorted([known, tagged]))
        self.assertEqual(self.fakes.instances(), {})

    def test_cleanup_waits_for_terminated(self):
        """An instance Lambda still lists as terminating is not done until it says terminated, or it is gone."""
        iid = self.launch({"klassify-install": INSTALL})
        calls = []
        real = self.client.instance

        def instance(instance_id):
            calls.append(instance_id)
            return {"id": instance_id, "status": "terminating"} if len(calls) < 3 else real(instance_id)
        self.client.instance = instance
        self.assertEqual(lambda_live.cleanup(self.client, INSTALL, [], wait=5, poll=0.05), [iid])
        self.assertGreaterEqual(len(calls), 3)

    def test_a_terminate_that_fails_once_is_sent_again(self):
        iid = self.launch({"klassify-install": INSTALL})
        real, calls = self.client.terminate, []

        def terminate(ids):
            calls.append(list(ids))
            if len(calls) == 1:
                raise LambdaError("unreachable")
            return real(ids)
        self.client.terminate = terminate
        self.assertEqual(lambda_live.cleanup(self.client, INSTALL, [], wait=5, poll=0.05, resend=0.1), [iid])
        self.assertGreaterEqual(len(calls), 2)

    def test_a_failed_listing_is_retried(self):
        iid = self.launch({"klassify-install": INSTALL})
        real, calls = self.client.instances, []

        def instances():
            calls.append(1)
            if len(calls) == 1:
                raise LambdaError("unreachable")
            return real()
        self.client.instances = instances
        self.assertEqual(lambda_live.cleanup(self.client, INSTALL, [], wait=5, poll=0.05), [iid])
        self.assertEqual(self.fakes.instances(), {})

    def test_cleanup_never_raises(self):
        iid = self.launch({"klassify-install": INSTALL})
        self.fakes.stop_lambda()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            done = lambda_live.cleanup(self.client, INSTALL, [iid], wait=0.5, poll=0.05)
        self.assertEqual(done, [])
        self.assertIn("https://cloud.lambdalabs.com/instances", err.getvalue())
        self.assertNotIn(LAMBDA_KEY, err.getvalue())
        self.fakes.start_lambda()

    def test_cleanup_without_ids_and_a_dead_api_still_says_where_to_look(self):
        self.fakes.stop_lambda()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(lambda_live.cleanup(self.client, INSTALL, [], wait=0.3, poll=0.05), [])
        self.assertIn("https://cloud.lambdalabs.com/instances", err.getvalue())
        self.fakes.start_lambda()


if __name__ == "__main__":
    unittest.main()
