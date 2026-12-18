"""The one live Lambda round trip (phase 4, Task 19). Skipped unless KLASS_LAMBDA_LIVE=1 and KLASS_LAMBDA_LIVE_KEY name a
real key: it launches the cheapest of the A6000 and the A10 with stock, runs probe-1, a short batch and a reattach on it,
and always terminates the instance (tests/lambda_live.py, whose cleanup tests/test_lambda_live_cleanup.py runs against
the fakes). It costs about $0.55 to $0.65 for a 30 minute run, $0.82 to $0.97 at the 45 minute deadline, plus tax.

KLASS_LAMBDA_LIVE_HF_TOKEN, when set, also downloads a gated repository on the same instance and checks the token is
cleared. The timings go to .superpowers/phase4-record/live.json (design section 14); no key, address or host key does.
"""
import os
import tempfile
import unittest

from tests import lambda_live
from tests.lambda_live import LIVE


@unittest.skipUnless(LIVE, "set KLASS_LAMBDA_LIVE=1 and KLASS_LAMBDA_LIVE_KEY")
class LiveRoundTrip(unittest.TestCase):
    def test_live_round_trip(self):
        key = os.environ["KLASS_LAMBDA_LIVE_KEY"]
        hf_token = os.environ.get("KLASS_LAMBDA_LIVE_HF_TOKEN") or None
        tmp = tempfile.TemporaryDirectory(prefix="klass-lambda-live-")
        self.addCleanup(tmp.cleanup)
        data = os.path.join(os.path.realpath(tmp.name), "data")
        client = lambda_live.LambdaClient(key)
        # registered before the launch: it runs whatever happens, and finds the instance by its install tag
        self.addCleanup(lambda_live.cleanup, client, lambda_live.install_id(data), [])
        try:
            out = lambda_live.run_live(os.path.realpath(tmp.name), key, deadline=lambda_live.DEADLINE,
                                       hf_token=hf_token, record_path=lambda_live.RECORD_PATH)
        except lambda_live.NoStock as e:
            self.skipTest(str(e))
        self.assertTrue(out["probe"]["ok"], out["probe"])
        self.assertEqual([c["status"] for c in out["probe"]["checks"] if c["n"] <= 3], ["pass"] * 3)
        self.assertEqual(out["batch"]["errors"], 0, out["batch"])
        self.assertEqual(out["batch"]["status"], "done")
        self.assertTrue(out["reattached"])
        self.assertEqual(out["servings"], 1, "the reattach must not launch a second instance")
        self.assertIn(out["instance_id"], out["terminated"])
        if hf_token:
            self.assertIs(out["gated_download"]["token_cleared"], True)


if __name__ == "__main__":
    unittest.main()
