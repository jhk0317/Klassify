"""Routes for endpoints, experiments and model lists (probes are added by probe_jobs)."""
from bench.harness import ProviderError

from .appstore import CALL_METHODS, InUse
from .endpoints import list_models
from . import review
from .routes_lambda import model_info
from .router import ROUTER


def _need(body, key):
    if key not in (body or {}):
        raise ValueError(f"{key}_required")
    return body[key]


def with_batch_status(ctx, exp):
    """The experiment with each batch's status, which only the bench store knows, its AgentDojo run's id and suites
    (None without one), and each Lambda model's server and serving (`lambda`; the manager is asked with no lock held)."""
    for b in (exp or {}).get("batches", []):
        row = ctx.store.batch(b["batch_id"])
        b["status"] = row["status"] if row else None
    if exp is not None:
        exp.update(review.counts(ctx, exp))
        exp["agentdojo"] = ctx.app.agentdojo_summary(exp["id"])
        for m in exp["models"]:
            info = model_info(ctx, m)
            if info is not None:
                m["lambda"] = info
    return exp


@ROUTER.route("GET", "/v1/endpoints")
def list_endpoints(ctx, params, query, body):
    return 200, {"endpoints": [{**e, "probe": ctx.app.latest_probe(e["id"])} for e in ctx.app.endpoints()]}


@ROUTER.route("POST", "/v1/endpoints")
def post_endpoint(ctx, params, query, body):
    call_method, base_url, model = _need(body, "call_method"), body.get("base_url") or "", _need(body, "model")
    with ctx.app.lock:
        found = ctx.app.find_endpoint(call_method, base_url, model)
        if found is not None:
            return 200, found
        return 201, ctx.app.create_endpoint(body.get("label") or model, call_method, base_url, model)


@ROUTER.route("DELETE", "/v1/endpoints/{id}")
def delete_endpoint(ctx, params, query, body):
    if ctx.app.endpoint(params["id"]) is None:
        return 404, {"error": "not_found"}
    if ctx.app.servings(params["id"], live=True):  # a Lambda server still billing, or not known to be gone
        return 409, {"error": "serving_live"}
    try:
        ctx.app.delete_endpoint(params["id"])
    except InUse:
        return 409, {"error": "endpoint_in_use"}
    return 204, None


@ROUTER.route("GET", "/v1/experiments")
def list_experiments(ctx, params, query, body):
    return 200, {"experiments": ctx.app.experiments()}


@ROUTER.route("POST", "/v1/experiments")
def post_experiment(ctx, params, query, body):
    return 201, ctx.app.create_experiment(_need(body, "name"))


@ROUTER.route("GET", "/v1/experiments/{id}")
def get_experiment(ctx, params, query, body):
    exp = with_batch_status(ctx, ctx.app.experiment(params["id"]))
    return (200, exp) if exp is not None else (404, {"error": "not_found"})


@ROUTER.route("POST", "/v1/experiments/{id}/models")
def post_experiment_model(ctx, params, query, body):
    try:
        ctx.app.add_model(params["id"], _need(body, "endpoint_id"), bool(body.get("accepted_with_failure")))
    except LookupError:
        return 404, {"error": "not_found"}
    return 200, with_batch_status(ctx, ctx.app.experiment(params["id"]))


@ROUTER.route("POST", "/v1/models/list")
def post_models_list(ctx, params, query, body):
    """The key in the body is used for this one request and never stored."""
    method = _need(body, "call_method")
    if method not in CALL_METHODS:
        raise ValueError("bad_call_method")
    try:
        models = list_models(method, body.get("base_url") or "", body.get("key") or None, ctx.secrets.get("openrouter"))
    except ProviderError as e:
        return 502, {"error": "models_unavailable", "detail": str(e)[:300]}
    return 200, {"models": models}


@ROUTER.route("DELETE", "/v1/experiments/{id}/models/{endpoint_id}")
def delete_experiment_model(ctx, params, query, body):
    ctx.app.remove_model(params["id"], params["endpoint_id"])
    return 204, None
