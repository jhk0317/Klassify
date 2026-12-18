"""Engine tests.

Every engine these tests start with its workers runs the sandbox monitor, which looks for docker. Unless the
environment names one (KLASS_DOCKER) or asks for the real one the way test_sandbox_docker_live does (KLASS_DOCKER_LIVE=1
with a DOCKER_CONTEXT), it finds a fake docker whose daemon is stopped, so no test reaches the developer's Docker, or the
shell's default context, by accident. Sandbox tests install their own fake.

The AgentDojo environment's base Python is KLASS_AGENTDOJO_PYTHON, set here to a path that does not exist unless
KLASS_AGENTDOJO_LIVE=1, so no test makes a real venv or reaches PyPI by accident, and an engine these tests start sees
AgentDojo as unavailable. AgentDojo tests pass their own fake Python (tests/fake_agentdojo_python.py).

Lambda Cloud, Hugging Face and ssh point at dead ends (127.0.0.1:9, a missing ssh) unless KLASS_LAMBDA_LIVE=1, so a
test that forgets its fake (tests/fake_lambda_api.py) fails on a closed port and never reaches a real service.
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

if os.environ.get("KLASS_AGENTDOJO_LIVE") != "1":
    os.environ["KLASS_AGENTDOJO_PYTHON"] = "/nonexistent/klassify-tests-python"

# CI sets KLASS_TEST_HANG_DUMP=<seconds>: a run still going after that long writes every thread's stack and exits, so a hang
# on a runner leaves a trace instead of a job cancelled with nothing to read.
if os.environ.get("KLASS_TEST_HANG_DUMP"):
    import faulthandler

    faulthandler.dump_traceback_later(float(os.environ["KLASS_TEST_HANG_DUMP"]), exit=True)

if os.environ.get("KLASS_LAMBDA_LIVE") != "1":
    os.environ["KLASS_LAMBDA_BASE_URL"] = "http://127.0.0.1:9/api/v1"
    os.environ["KLASS_HF_BASE_URL"] = "http://127.0.0.1:9"
    os.environ["KLASS_SSH"] = "/nonexistent/klassify-tests-ssh"
