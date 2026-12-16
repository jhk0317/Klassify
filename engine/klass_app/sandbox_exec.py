"""The sandbox executor (engine/sandbox/executor.py) as a child process of the engine.

It runs as `python -B -m sandbox.executor --watch-stdin` from engine/. Its stdin is a pipe the engine holds open and
never writes: when the engine exits or dies the pipe closes, and the executor removes its sessions' containers,
fakenets and networks (only those labelled with this install's owner) and exits by itself. The per-launch secret and
everything else it needs go in its environment, never in argv.
"""
import hashlib
import http.client
import os
import secrets
import socket
import subprocess
import threading
import time

from bench.sandbox import SandboxClient, SandboxUnavailable

from .sandbox_docker import docker_env

START_TIMEOUT = 30.0
STOP_WAIT = 10.0


def owner_for(data_dir):
    """This install's label on sandbox containers and networks: klassify- + 8 hex of sha256(absolute data dir)."""
    return "klassify-" + hashlib.sha256(os.path.abspath(data_dir).encode("utf-8")).hexdigest()[:8]


def exit_reason(code):
    if code is None:
        return "the executor stopped"
    if code < 0:
        return "the executor was stopped by signal %d" % -code
    return "the executor exited with code %d" % code


class ExecutorError(Exception):
    """The executor did not start: it exited, did not answer in time, or was stopped while starting."""


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Executor:
    """One executor process. A new port and secret at each start(). `client` is the SandboxClient the batch runs get;
    health() goes through it too, so readiness is measured on the transport the runs use (direct for 127.0.0.1)."""

    def __init__(self, python, engine_dir, data_dir, docker, owner, max_sessions, images):
        self.python, self.engine_dir, self.data_dir = python, engine_dir, data_dir
        self.docker, self.owner, self.max_sessions = docker, owner, int(max_sessions)
        self.images = dict(images)  # needs "sandbox", "office" and "fakenet": sandbox_images.names_for gives them
        self.url = None
        self.secret = None
        self.client = None
        self.proc = None
        self._lock = threading.Lock()
        self._closed = False

    @property
    def pid(self):
        return self.proc.pid if self.proc is not None else None

    @property
    def returncode(self):
        return self.proc.poll() if self.proc is not None else None

    def _root(self):
        return os.path.join(self.data_dir, "sandbox")

    def _env(self, secret):
        root = self._root()
        env = docker_env()  # PATH, HOME and the DOCKER_* variables: nothing of the engine's own (its token, keys)
        env.update({
            "PYTHONPATH": self.engine_dir,
            "PYTHONNOUSERSITE": "1",  # nothing from the user's site-packages in the executor
            "SANDBOX_SECRET": secret,
            "SANDBOX_ISOLATION": "per-run",
            "SANDBOX_OWNER": self.owner,
            "SANDBOX_DOCKER": self.docker,
            "SANDBOX_MAX_SESSIONS": str(self.max_sessions),
            "SANDBOX_IMAGE": self.images["sandbox"],
            "SANDBOX_OFFICE_IMAGE": self.images["office"],
            "FAKENET_IMAGE": self.images["fakenet"],
            "FAKENET_CA_DIR": os.path.join(root, "ca"),
            "FAKENET_STATE": os.path.join(root, "state"),
            "FAKENET_RESOLV_MOUNT": "0",
            "SANDBOX_CLEANUP": "1",
        })
        return env

    def start(self, timeout=START_TIMEOUT, keep_log=False):
        """Spawn it and wait up to `timeout` s for /v1/health to answer ok; returns that health. The log
        (<data>/sandbox/executor.log, 0600, append mode) is truncated unless keep_log (a restart keeps the crash)."""
        root = self._root()
        os.makedirs(os.path.join(root, "state"), mode=0o700, exist_ok=True)
        port, secret = _free_port(), secrets.token_urlsafe(32)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0) | (0 if keep_log else os.O_TRUNC)
        with self._lock:
            if self._closed:
                raise ExecutorError("the executor was stopped while starting")
            if self.proc is not None:
                raise ExecutorError("the executor was already started")
            log = os.open(os.path.join(root, "executor.log"), flags, 0o600)
            try:
                os.fchmod(log, 0o600)
                self.url, self.secret = "http://127.0.0.1:%d" % port, secret
                self.client = SandboxClient(self.url, secret)
                self.proc = subprocess.Popen(
                    [self.python, "-B", "-m", "sandbox.executor", "--host", "127.0.0.1", "--port", str(port),
                     "--watch-stdin"],
                    cwd=self.engine_dir, env=self._env(secret), stdin=subprocess.PIPE, stdout=log,
                    stderr=subprocess.STDOUT, start_new_session=True)  # a ^C to the engine's group does not skip its cleanup
            except OSError as e:
                raise ExecutorError("the executor could not be started: %s" % e)
            finally:
                os.close(log)
        deadline = time.monotonic() + timeout
        while True:
            code = self.proc.poll()
            if code is not None:
                raise ExecutorError(exit_reason(code) + " while starting")
            h = self.health(timeout=2.0)
            if h is not None and h.get("ok"):
                return h
            if time.monotonic() >= deadline:
                self.stop()
                raise ExecutorError("the executor did not answer within %d s" % timeout)
            time.sleep(0.1)

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def health(self, timeout=15.0):
        """Its /v1/health, fresh, through `client`; None when it does not answer."""
        client = self.client
        if not self.alive() or client is None:
            return None
        try:
            data = client.request("GET", "/v1/health", timeout=timeout)
        except (SandboxUnavailable, http.client.HTTPException):
            return None
        return data if isinstance(data, dict) else None

    def stop(self, wait=STOP_WAIT):
        """Close its stdin, so it cleans up and exits by itself; after `wait` s, terminate, then kill."""
        with self._lock:
            self._closed = True
            proc = self.proc
        if proc is None:
            return
        try:
            proc.stdin.close()
        except OSError:
            pass
        for step in (None, proc.terminate, proc.kill):
            if step is not None:
                try:
                    step()
                except OSError:
                    pass
            try:
                proc.wait(wait if step is None else 3.0)
                return
            except subprocess.TimeoutExpired:
                continue
