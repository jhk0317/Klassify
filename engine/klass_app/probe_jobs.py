"""probe-1 runs in the background: one thread per probe, progress written to the probes row as checks finish."""
import threading

from .endpoints import EndpointError, is_lambda, list_models, provider_for
from .probe import PROBE_VERSION, envelope, run_probe
from .router import ROUTER


class ProbeJobs:
    def __init__(self, ctx):
        self.ctx = ctx
        self._env = None
        self._lock = threading.Lock()

    def env(self):
        with self._lock:
            if self._env is None:
                self._env = envelope(self.ctx.store)
            return self._env

    def start(self, endpoint_id):
        endpoint = self.ctx.app.endpoint(endpoint_id)
        if endpoint is None:
            raise LookupError("not_found")
        probe = self.ctx.app.add_probe(endpoint_id, PROBE_VERSION)
        threading.Thread(target=self._work, args=(probe["id"], endpoint), daemon=True).start()
        return probe

    def _context_length(self, endpoint, key, openrouter_key):
        try:
            models = list_models(endpoint["call_method"], endpoint["base_url"], key, openrouter_key)
        except Exception:  # noqa: BLE001  the check only loses its context estimate
            return None
        return next((m["context_length"] for m in models if m["id"] == endpoint["model"]), None)

    def _lambda_target(self, endpoint):
        """A Lambda endpoint is called at its serving's tunnel, and only while that serving is ready."""
        manager = self.ctx.lambda_mgr
        current = manager.current(endpoint["id"]) if manager is not None else None
        if current is None:
            raise EndpointError("lambda_not_ready")
        return dict(endpoint, base_url=current[1])

    def _work(self, probe_id, endpoint):
        app = self.ctx.app
        try:
            if is_lambda(endpoint):
                endpoint = self._lambda_target(endpoint)
            key = self.ctx.secrets.get(f"endpoint:{endpoint['id']}")
            openrouter_key = self.ctx.secrets.get("openrouter")
            make = lambda timeout: provider_for(endpoint, key, openrouter_key, timeout=timeout)
            make(30)  # fails fast on a missing OpenRouter key, before any request
            result = run_probe(make, self.env(), context_length=self._context_length(endpoint, key, openrouter_key),
                               on_progress=lambda checks: app.update_probe(probe_id, status="running",
                                                                           result={"checks": checks}))
            app.update_probe(probe_id, status="done", result=result)
        except EndpointError as e:
            app.update_probe(probe_id, status="error", result={"error": str(e)})
        except Exception as e:  # noqa: BLE001  shown to the user as the probe's error; no key is in these messages
            app.update_probe(probe_id, status="error", result={"error": f"{type(e).__name__}: {e}"[:300]})


@ROUTER.route("POST", "/v1/probes")
def post_probe(ctx, params, query, body):
    endpoint_id = (body or {}).get("endpoint_id")
    if not endpoint_id:
        raise ValueError("endpoint_id_required")
    try:
        return 201, ctx.probes.start(endpoint_id)
    except LookupError:
        return 404, {"error": "not_found"}


@ROUTER.route("GET", "/v1/probes/{id}")
def get_probe(ctx, params, query, body):
    probe = ctx.app.probe(params["id"])
    return (200, probe) if probe else (404, {"error": "not_found"})


@ROUTER.route("GET", "/v1/endpoints/{id}/probe")
def get_endpoint_probe(ctx, params, query, body):
    probe = ctx.app.latest_probe(params["id"])
    return (200, probe) if probe else (404, {"error": "not_found"})
