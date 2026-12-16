"""Engine tests.

Every engine these tests start with its workers runs the sandbox monitor, which looks for docker. Unless the
environment names one (KLASS_DOCKER) or asks for the real one (KLASS_DOCKER_LIVE), it finds a fake docker whose
daemon is stopped, so no test reaches the developer's Docker by accident. Sandbox tests install their own fake.
"""
import atexit
import os
import shutil
import tempfile

if not os.environ.get("KLASS_DOCKER") and not os.environ.get("KLASS_DOCKER_LIVE"):
    from tests import fake_docker

    _dir = tempfile.mkdtemp(prefix="klass-fake-docker-")
    atexit.register(shutil.rmtree, _dir, True)
    os.environ["KLASS_DOCKER"] = fake_docker.install(_dir, {"down": True})
