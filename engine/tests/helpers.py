"""Shared test helpers: one seed database built per test run (building it imports and validates 4.3.1)."""
import os
import shutil
import tempfile
import threading

from klass_app.sets import unpack

_SEED = {"path": None}
_LOCK = threading.Lock()


def seed_path():
    """Path of a 4.3.1 seed DB built once for the whole test run (or KLASS_TEST_SEED if set, to reuse a build)."""
    with _LOCK:
        unpack()
        if _SEED["path"] is None:
            given = os.environ.get("KLASS_TEST_SEED")
            if given and os.path.isfile(given):
                _SEED["path"] = given
            else:
                from klass_app.seed import build_seed
                d = tempfile.mkdtemp(prefix="klass-seed-")
                path = os.path.join(d, "bench-4.3.1.db")
                build_seed(path)
                _SEED["path"] = path
        return _SEED["path"]


def data_dir_with_seed():
    """A fresh data dir holding a copy of the seed as bench.db."""
    d = tempfile.mkdtemp(prefix="klass-data-")
    shutil.copy2(seed_path(), os.path.join(d, "bench.db"))
    return d


class FakeOpenAI:
    """The scripted OpenAI-compatible server (tests/fake_openai_server.py) in a thread. `.base_url` ends in /v1."""

    def __init__(self):
        from http.server import ThreadingHTTPServer
        from tests.fake_openai_server import Handler
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class Engine:
    """A real engine server on an ephemeral port, in a thread. `call(method, path, body, token=...)` -> (status, json)."""

    def __init__(self, data_dir=None, workers=True):
        from klass_app.server import build_context, make_server
        self.token = "test-token-" + os.urandom(8).hex()
        self.data_dir = data_dir or data_dir_with_seed()
        self.ctx = build_context(self.data_dir, seed_path(), workers=workers)
        self.server = make_server(self.token, self.ctx)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def call(self, method, path, body=None, token="__default__"):
        import json
        import urllib.error
        import urllib.request
        headers = {"Content-Type": "application/json"}
        token = self.token if token == "__default__" else token
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read().decode()
                return r.status, (json.loads(raw) if raw else None), raw
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            return e.code, (json.loads(raw) if raw else None), raw

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.ctx.close()


def sandbox_record(images="a", docker_version="27.3.1"):
    """A spec.app.sandboxes entry as SandboxManager.record() gives it; `images` varies the image ids."""
    return {"runtime": "runc", "docker_version": docker_version, "os": "linux", "arch": "aarch64", "isolation": "per-run",
            "images": {n: "sha256:" + images * 64 for n in ("fakenet", "base", "sandbox", "office")},
            "source_hash": "f" * 64}


class FakeSandbox:
    """Stands in for SandboxManager (ctx.sandbox) in batch tests: settable states, the calls it got, and its callbacks,
    which a test fires by hand (`fire`). Docker `missing` by default, as on a computer without it."""

    OFF_URL = "http://127.0.0.1:9"

    def __init__(self, docker_state="missing", images_state="none", client=None):
        from bench.sandbox import SandboxClient
        self.docker_state, self.docker_version = docker_state, "27.3.1"
        self.images_state, self.image_reason = images_state, None
        self.executor_state, self.executor_reason = "off", None
        self.is_ready, self.the_record = False, None
        self.can_run = True  # what ensure_running() answers
        self.calls = []
        self.callbacks = {"ready": [], "lost": [], "prepare_end": [], "failed": []}
        self.live_client = client
        self.off_client = SandboxClient(self.OFF_URL, "")

    @classmethod
    def ready_with(cls, record, client=None):
        fake = cls("ready", "ready", client=client)
        fake.become_ready(record)
        return fake

    def become_ready(self, record):
        self.docker_state, self.images_state, self.image_reason = "ready", "ready", None
        self.executor_state, self.executor_reason = "ready", None
        self.is_ready, self.the_record = True, record

    def fire(self, kind, *args):
        for cb in list(self.callbacks[kind]):
            cb(*args)

    # --- the SandboxManager surface the runner uses -------------------------------------------------------------
    def start(self):
        self.calls.append("start")

    def stop(self):
        pass

    def status(self):
        known = self.docker_state not in ("missing", "stopped")
        return {"docker": {"state": self.docker_state, "version": self.docker_version if known else None, "arch": None,
                           "mem_bytes": None, "cpus": None},
                "image": {"state": self.images_state, "step": None, "steps": 5, "step_name": None,
                          "reason": self.image_reason, "size_bytes": None, "built_at": None},
                "executor": {"state": self.executor_state, "reason": self.executor_reason},
                "runs_at_once": 1, "owner": "klassify-00000000"}

    def ready(self):
        return self.is_ready

    def record(self):
        return dict(self.the_record) if self.is_ready and self.the_record else None

    def client(self):
        return self.live_client if self.is_ready and self.live_client is not None else self.off_client

    def prepare(self):
        from klass_app.sandbox_manager import DockerNotReady
        self.calls.append("prepare")
        if self.docker_state != "ready":
            raise DockerNotReady("docker_not_ready")
        self.images_state = "building"
        return self.status()

    def cancel_prepare(self):
        self.calls.append("cancel_prepare")
        return self.status()

    def ensure_running(self):
        self.calls.append("ensure_running")
        return self.can_run

    def on_ready(self, cb):
        self.callbacks["ready"].append(cb)

    def on_lost(self, cb):
        self.callbacks["lost"].append(cb)

    def on_prepare_end(self, cb):
        self.callbacks["prepare_end"].append(cb)

    def on_failed(self, cb):
        self.callbacks["failed"].append(cb)
