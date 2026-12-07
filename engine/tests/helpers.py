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
