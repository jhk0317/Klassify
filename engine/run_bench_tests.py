"""Run the vendored Bench test suite, minus the single cases ENGINE_SOURCE.json lists under excluded_test_cases.

Usage (from engine/): python3 run_bench_tests.py   (set BENCH_QUICK=1 to skip the long 4.x sweeps)

docker reaches no daemon here unless KLASS_DOCKER_LIVE=1 and DOCKER_CONTEXT names a context (the engine tests' live
gate): bench/tests/test_sandbox.py asks `docker image inspect` when it is imported, on whatever context the shell uses,
and when an image answers its Docker tests start containers and write sandbox/net/state/ in this checkout.
"""
import json
import os
import sys
import unittest

from klass_app.sets import unpack

HERE = os.path.dirname(os.path.abspath(__file__))
NO_DAEMON = "unix:///nonexistent/klassify-bench.sock"


def docker_live(env):
    """The live gate, the same as engine/tests' (tests.live; not imported: that installs the tests' fake docker)."""
    return env.get("KLASS_DOCKER_LIVE") == "1" and bool(env.get("DOCKER_CONTEXT"))


def isolate_docker(env):
    """Unless the live gate holds, point docker at no socket. DOCKER_CONTEXT goes: it would override DOCKER_HOST."""
    if docker_live(env):
        return
    env["DOCKER_HOST"] = NO_DAEMON
    env.pop("DOCKER_CONTEXT", None)


def _flatten(suite):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from _flatten(t)
        else:
            yield t


def build_suite():
    with open(os.path.join(HERE, "ENGINE_SOURCE.json"), encoding="utf-8") as f:
        skip = json.load(f).get("excluded_test_cases", {})
    loaded = unittest.defaultTestLoader.discover(os.path.join(HERE, "bench", "tests"), top_level_dir=HERE)
    kept, dropped = unittest.TestSuite(), []
    for t in _flatten(loaded):
        (dropped.append(t.id()) if t.id() in skip else kept.addTest(t))
    missing = sorted(set(skip) - set(dropped))
    if missing:  # an excluded case that no longer exists means the list is stale
        raise SystemExit("excluded_test_cases not found: " + ", ".join(missing))
    return kept, dropped


def main():
    isolate_docker(os.environ)  # before any bench test is imported
    sys.path.insert(0, HERE)
    unpack()
    suite, dropped = build_suite()
    print(f"skipping {len(dropped)} excluded case(s)", file=sys.stderr)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)


if __name__ == "__main__":
    main()
