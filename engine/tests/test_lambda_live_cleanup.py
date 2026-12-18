"""The live Lambda test's body and its cleanup (phase 4, Task 19), against the fakes: whatever goes wrong in
tests.lambda_live.run_live, every instance of this install ends terminated, and the cleanup itself never raises.

tests/lambda_fakes.py gives the fake Lambda API, Hugging Face Hub and ssh. Nothing here writes the record (the live
test alone does) or reaches a network.
"""
import contextlib
import io
import os
import tempfile
import time
import unittest

from klass_app.lambda_api import LambdaClient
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
        self.assertEqual(out["batch"]["errors"], 0)
        self.assertEqual(out["batch"]["rows"], 6)
        self.assertGreater(out["batch"]["runs"], 6)
        self.assertEqual(out["servings"], 1)
        self.assertTrue(out["reattached"])
        self.assertIs(out["gated_download"]["token_cleared"], True)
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
