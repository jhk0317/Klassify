"""The engine's local HTTP API: 127.0.0.1 only, every request carries the per-launch bearer token, JSON in and out.

Only the Electron main process talks to it. stdout is reserved for the one ready line (see __main__), so nothing here
prints; request logging is off and errors go to stderr without request bodies.
"""
import hmac
import json
import os
import platform
import socketserver
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from bench.store import Store

from . import routes_agentdojo, routes_app, routes_lambda, routes_review, routes_runs, routes_sandbox, runner  # noqa: F401  (importing the routes_* modules registers their routes; runner starts the workers)
from .agentdojo_env import AgentDojoEnv
from .agentdojo_sched import AgentDojoScheduler
from .appstore import AppStore
from .lambda_manager import LambdaManager, _billable
from .probe import PROBE_VERSION
from .probe_jobs import ProbeJobs  # also registers the probe routes
from .router import ROUTER
from .sandbox_manager import SandboxManager
from .secrets import Secrets
from .seed import SET_ID, SET_VERSION, engine_version as manifest_engine_version, ensure_data

MAX_BODY = 4 * 1024 * 1024


class Context:
    """What route handlers see: the bench Store, the app store (Task 4), secrets, probe jobs (Task 7), the sandbox,
    AgentDojo's environment and scheduler."""

    def __init__(self, data_dir, store, secrets, engine_version, seed_mismatch, app=None):
        self.data_dir = data_dir
        self.store = store
        self.secrets = secrets
        self.engine_version = engine_version
        self.seed_mismatch = seed_mismatch
        self.app = app
        self.probes = None
        self.batches = None
        self.judges = None
        self.judge_note = None  # {"code": "key" | "credit" | "other"} while the judge cannot decide
        self.sandbox = None  # SandboxManager: Docker, the images, the executor process
        self.agentdojo_env = None  # AgentDojoEnv: the one of this data folder, shared by the routes and the scheduler
        self.agentdojo = None  # AgentDojoScheduler: AgentDojo's runner processes
        self.lambda_mgr = None  # LambdaManager: Lambda servings; the probe resolves a lambda:// endpoint through it

    def close(self):
        if self.lambda_mgr is not None:  # first of all: its workers and tunnels stop, and nothing is terminated
            self.lambda_mgr.stop()
        if self.sandbox is not None:  # first: the executor and any prepare stop before the workers and stores
            self.sandbox.stop()
        if self.agentdojo is not None:  # the runners end and their readers stop writing before the stores close
            self.agentdojo.stop()
        if self.agentdojo_env is not None:  # an install the engine's exit would cut off ends cancelled
            self.agentdojo_env.cancel()
        for worker in (self.batches, self.judges):
            if worker is not None:
                worker.stop()
        self.store.close()
        if self.app is not None:
            self.app.close()


def build_context(data_dir, seed_path, *, workers=True):
    db = ensure_data(data_dir, seed_path)
    store = Store(db)
    version = manifest_engine_version()
    ctx = Context(data_dir, store, Secrets(), version, store.get_meta("app:engine_version") != version)
    ctx.app = AppStore(os.path.join(data_dir, "app.db"))
    ctx.app.mark_interrupted()  # a probe still "running" at start was cut off when the app last quit
    ctx.probes = ProbeJobs(ctx)
    ctx.sandbox = SandboxManager(ctx)  # asks Docker nothing until its monitor runs, which start_workers starts
    # One environment per data folder (its constructor removes an env-* folder without a marker, so a second one would
    # take this one's running install for a cut-off one); the scheduler's thread starts with the workers.
    ctx.agentdojo_env = AgentDojoEnv(data_dir)
    ctx.agentdojo = AgentDojoScheduler(ctx)
    ctx.lambda_mgr = LambdaManager(ctx)  # reads the rows only; its monitor starts with the workers
    if workers:
        runner.start_workers(ctx)
    return ctx


class HTTPError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


@ROUTER.route("GET", "/v1/health")
def health(ctx, params, query, body):
    return 200, {"ok": True, "engine_version": ctx.engine_version, "set": {"id": SET_ID, "version": SET_VERSION},
                 "probe_version": PROBE_VERSION, "python": platform.python_version(), "python_path": sys.executable, "data_dir": ctx.data_dir, "seed_mismatch": ctx.seed_mismatch}


def _guard_lambda_key(ctx, value):
    """The Lambda key cannot be cleared or changed while an instance bills or may (LambdaManager.bills_or_may: a
    launch reserved or in flight and an orphan notice too): the engine could no longer end it. The first push at startup
    (nothing stored) always passes. The manager is asked with no lock held."""
    stored = ctx.secrets.get("lambda")
    if stored is None or value == stored or ctx.lambda_mgr is None:
        return
    if ctx.lambda_mgr.bills_or_may() or any(_billable(row) for row in ctx.app.servings(live=True)):
        raise HTTPError(409, "lambda_instance_on")


@ROUTER.route("PUT", "/v1/secrets/{name}")
def put_secret(ctx, params, query, body):
    name = params["name"]
    if not Secrets.valid_name(name):
        raise HTTPError(400, "bad_secret_name")
    value = (body or {}).get("value")
    if value is not None and not isinstance(value, str):
        raise HTTPError(400, "bad_secret_value")
    if name == "lambda":
        _guard_lambda_key(ctx, value)
    ctx.secrets.set(name, value)
    if name == "openrouter":
        runner.key_changed(ctx)
    return 204, None


class LocalServer(ThreadingHTTPServer):
    """http.server's server_bind looks the host up with socket.getfqdn, which can stall for seconds on a Mac whose
    resolver is slow (a CI runner held every engine start past 5 s); the name is never used, so the address stands in."""

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def make_server(token, ctx):
    expected = ("Bearer " + token).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        server_version = "klass-engine"

        def log_message(self, fmt, *args):  # no request log: stdout is the ready line, stderr stays quiet
            pass

        def _send(self, status, payload):
            data = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            if data:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if data:
                self.wfile.write(data)

        def _handle(self, method):
            given = (self.headers.get("Authorization") or "").encode("utf-8")
            if not hmac.compare_digest(given, expected):
                return self._send(401, {"error": "unauthorized"})
            url = urlparse(self.path)
            fn, params = ROUTER.match(method, url.path)
            if fn is None:
                return self._send(404 if params == "not_found" else 405, {"error": params})
            try:
                body = {}
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_BODY:
                    raise HTTPError(413, "body_too_large")
                if length:
                    body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                    if not isinstance(body, dict):
                        raise HTTPError(400, "body_must_be_object")
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                status, payload = fn(ctx, params, query, body)
            except HTTPError as e:
                status, payload = e.status, {"error": e.code}
            except ValueError as e:  # validation codes raised by the stores
                status, payload = 400, {"error": str(e)}
            except Exception as e:  # noqa: BLE001  never echo request data; the type is enough to find it
                traceback.print_exc(file=sys.stderr)
                status, payload = 500, {"error": f"internal_error:{type(e).__name__}"}
            self._send(status, payload)

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def do_PUT(self):
            self._handle("PUT")

        def do_DELETE(self):
            self._handle("DELETE")

    server = LocalServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    return server
