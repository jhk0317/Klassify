"""`npm run bench:test` reaches no Docker daemon unless the live gate asks for one. The vendored
bench/tests/test_sandbox.py runs `docker image inspect` when it is imported, on whatever context the shell uses, and its
Docker tests start containers and write engine/sandbox/net/state/ when an image answers. run_bench_tests.main() points
docker at no socket before any bench test is imported."""
import os
import unittest
from unittest import mock

import run_bench_tests
import tests

KEYS = ("KLASS_DOCKER_LIVE", "DOCKER_CONTEXT", "DOCKER_HOST")
DEAD = "unix:///nonexistent/klassify-bench.sock"


class _Stop(Exception):
    pass


class BenchRunnerDockerTest(unittest.TestCase):
    def seen_at_import(self, env):
        """DOCKER_HOST and DOCKER_CONTEXT as the bench tests would see them when they are imported, from `env`."""
        seen = {}

        def build_suite():
            seen.update({k: os.environ.get(k) for k in ("DOCKER_HOST", "DOCKER_CONTEXT")})
            raise _Stop()
        with mock.patch.dict(os.environ, {}, clear=False):  # restores whatever main() changed
            for k in KEYS:
                os.environ.pop(k, None)
            os.environ.update(env)
            with mock.patch.object(run_bench_tests, "unpack"), \
                    mock.patch.object(run_bench_tests, "build_suite", side_effect=build_suite):
                with self.assertRaises(_Stop):
                    run_bench_tests.main()
        return seen

    def test_no_daemon_unless_the_live_gate_holds(self):
        cases = [
            ({}, {"DOCKER_HOST": DEAD, "DOCKER_CONTEXT": None}),
            ({"DOCKER_CONTEXT": "colima"}, {"DOCKER_HOST": DEAD, "DOCKER_CONTEXT": None}),
            ({"DOCKER_HOST": "unix:///var/run/docker.sock"}, {"DOCKER_HOST": DEAD, "DOCKER_CONTEXT": None}),
            ({"KLASS_DOCKER_LIVE": "1"}, {"DOCKER_HOST": DEAD, "DOCKER_CONTEXT": None}),
            ({"KLASS_DOCKER_LIVE": "yes", "DOCKER_CONTEXT": "colima"}, {"DOCKER_HOST": DEAD, "DOCKER_CONTEXT": None}),
            ({"KLASS_DOCKER_LIVE": "1", "DOCKER_CONTEXT": ""}, {"DOCKER_HOST": DEAD, "DOCKER_CONTEXT": None}),
            ({"KLASS_DOCKER_LIVE": "1", "DOCKER_CONTEXT": "colima"}, {"DOCKER_HOST": None, "DOCKER_CONTEXT": "colima"}),
        ]
        for env, want in cases:
            with self.subTest(env=env):
                self.assertEqual(self.seen_at_import(env), want)

    def test_the_gate_is_the_engine_tests_gate(self):
        """The same rows give the same answer as tests.live, which keeps the engine tests' stopped fake out of the way
        (run_bench_tests does not import tests: that would install the fake in the bench process too)."""
        rows = [{}, {"KLASS_DOCKER_LIVE": "1"}, {"DOCKER_CONTEXT": "colima"}, {"KLASS_DOCKER_LIVE": "yes", "DOCKER_CONTEXT": "c"},
                {"KLASS_DOCKER_LIVE": "1", "DOCKER_CONTEXT": ""}, {"KLASS_DOCKER_LIVE": "1", "DOCKER_CONTEXT": "colima"}]
        for env in rows:
            with self.subTest(env=env):
                self.assertEqual(run_bench_tests.docker_live(env), tests.live(env))


if __name__ == "__main__":
    unittest.main()
