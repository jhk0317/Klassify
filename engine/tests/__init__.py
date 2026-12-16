"""Engine tests.

Every engine these tests start with its workers runs the sandbox monitor, which looks for docker. Unless the
environment names one (KLASS_DOCKER) or asks for the real one the way test_sandbox_docker_live does (KLASS_DOCKER_LIVE=1
with a DOCKER_CONTEXT), it finds a fake docker whose daemon is stopped, so no test reaches the developer's Docker, or the
shell's default context, by accident. Sandbox tests install their own fake.
"""
import atexit
import os
import shutil
import tempfile


def live(env):
    """The live gate: KLASS_DOCKER_LIVE=1 with a DOCKER_CONTEXT named. run_bench_tests.docker_live is the same."""
    return env.get("KLASS_DOCKER_LIVE") == "1" and bool(env.get("DOCKER_CONTEXT"))


LIVE = live(os.environ)

if not os.environ.get("KLASS_DOCKER") and not LIVE:
    from tests import fake_docker

    _dir = tempfile.mkdtemp(prefix="klass-fake-docker-")
    atexit.register(shutil.rmtree, _dir, True)
    os.environ["KLASS_DOCKER"] = fake_docker.install(_dir, {"down": True})
