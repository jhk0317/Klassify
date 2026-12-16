"""Find the docker binary and ask the daemon what it is. The engine's whole view of Docker."""
import json
import os
import shutil
import subprocess
import threading
import time

_FALLBACKS = (
    "/opt/homebrew/bin/docker",
    "/usr/local/bin/docker",
    "~/.docker/bin/docker",
    "/Applications/Docker.app/Contents/Resources/bin/docker",
)


def _runnable(path):
    return os.path.isfile(path) and os.access(path, os.X_OK)


def find_docker(env, packaged):
    """KLASS_DOCKER (unpackaged only), then PATH, then the usual install places. None when absent."""
    override = env.get("KLASS_DOCKER")
    if override and not packaged and _runnable(override):
        return override
    found = shutil.which("docker", path=env.get("PATH", ""))
    if found:
        return found
    for cand in _FALLBACKS:
        cand = os.path.expanduser(cand)
        if _runnable(cand):
            return cand
    return None


_DAEMON_VARS = ("HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
                "SSH_AUTH_SOCK",  # an ssh:// context or DOCKER_HOST reaches the daemon through the agent
                "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY")  # a TLS DOCKER_HOST


def docker_env():
    """The minimal environment every docker call gets: PATH plus the variables that pick and reach the daemon."""
    env = {"PATH": os.environ.get("PATH", "")}
    for key in _DAEMON_VARS:
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


def _result(state, error="", **kw):
    out = {"state": state, "version": None, "os": None, "arch": None, "mem_bytes": None, "cpus": None, "error": error[:300]}
    out.update(kw)
    return out


def detect(docker, run=subprocess.run):
    """missing: no binary. stopped: the daemon did not answer (non-zero exit, timeout, unreadable binary).
    unsupported: the daemon is not Linux. ready otherwise."""
    if docker is None:
        return _result("missing")
    env = docker_env()

    def ask(fmt, what):
        try:
            p = run([docker, what, "--format", fmt], capture_output=True, text=True, timeout=10, env=env)
        except FileNotFoundError:
            return None, "missing"
        except OSError as e:  # PermissionError, exec format error, ...
            return None, "stopped:" + str(e)
        except subprocess.TimeoutExpired:
            return None, "stopped:docker %s timed out" % what
        if p.returncode != 0:
            return None, "stopped:" + (p.stderr or "")
        try:
            data = json.loads(p.stdout)
        except ValueError:
            return None, "stopped:docker %s printed something unreadable" % what
        return (data if isinstance(data, dict) else {}), None

    server, err = ask("{{json .Server}}", "version")
    if err is None:
        info, err = ask("{{json .}}", "info")
    if err == "missing":
        return _result("missing")
    if err:
        return _result("stopped", err.split(":", 1)[1].strip())
    if server.get("Os") != "linux":
        return _result("unsupported", "daemon OS is %s" % server.get("Os"), version=server.get("Version"),
                       os=server.get("Os"), arch=server.get("Arch"))
    return _result("ready", version=server.get("Version"), os=server.get("Os"), arch=server.get("Arch"),
                   mem_bytes=info.get("MemTotal"), cpus=info.get("NCPU"))


def max_sessions(mem_bytes):
    """SANDBOX_MAX_SESSIONS: one session per GiB beyond 1 GiB (at most 4), plus the one batch.py keeps free."""
    if mem_bytes is None:
        return 2
    mem_mib = int(mem_bytes) // (1024 * 1024)
    return max(1, min(4, (mem_mib - 1024) // 1024)) + 1


class Detector:
    """A cached detect(): get() reruns it after ttl seconds, or at once with fresh=True."""

    def __init__(self, docker, ttl=10.0, clock=time.monotonic, run=subprocess.run):
        self.docker, self.ttl, self.clock, self._run = docker, ttl, clock, run
        self._lock = threading.Lock()
        self._cache = None  # (taken_at, value), replaced as one unit

    def get(self, fresh=False):
        with self._lock:
            if fresh or self._cache is None or self.clock() - self._cache[0] >= self.ttl:
                value = detect(self.docker, self._run)
                self._cache = (self.clock(), value)  # stamped after detect, so a slow daemon does not stampede the waiters
            return dict(self._cache[1])
