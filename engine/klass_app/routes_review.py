"""Routes for the review screen: the queue, saving a person's review and the history of one check."""
from . import retry, review, runner, scorecard_view
from .routes_runs import _run_active
from .router import ROUTER

STATUS = {"no_result": 404, "busy": 409}


def _error(status, code):
    return status, {"error": code}


def _result_id(params):
    try:
        return int(params["id"])
    except ValueError:
        return None


@ROUTER.route("GET", "/v1/experiments/{id}/review")
def get_review(ctx, params, query, body):
    exp = ctx.app.experiment(params["id"])
    if exp is None:
        return _error(404, "not_found")
    return 200, review.queue(ctx, exp)


@ROUTER.route("POST", "/v1/results/{id}/review")
def post_review(ctx, params, query, body):
    rid = _result_id(params)
    if rid is None:
        return _error(404, "no_result")
    try:
        return 200, review.save(ctx, rid, body.get("check_id") or "", body.get("outcome") or "", body.get("reason") or "")
    except ValueError as e:
        return _error(STATUS.get(str(e), 400), str(e))


@ROUTER.route("GET", "/v1/results/{id}/review/{check_id}/history")
def get_history(ctx, params, query, body):
    rid = _result_id(params)
    events = review.history(ctx, rid, params["check_id"]) if rid is not None else None
    return (200, events) if events is not None else _error(404, "not_found")


@ROUTER.route("GET", "/v1/experiments/{id}/scorecard")
def get_scorecard(ctx, params, query, body):
    exp = ctx.app.experiment(params["id"])
    if exp is None:
        return _error(404, "not_found")
    try:
        return 200, scorecard_view.build(ctx, exp)
    except ValueError as e:
        return _error(409, str(e))


@ROUTER.route("POST", "/v1/experiments/{id}/retries")
def post_retry(ctx, params, query, body):
    """Start a new batch for one model with only its retryable errors, or only the arms it never ran."""
    exp = ctx.app.experiment(params["id"])
    endpoint_id, kind = body.get("endpoint_id"), body.get("kind")
    if exp is None or endpoint_id not in {m["id"] for m in exp["models"]}:
        return _error(404, "not_found")
    if kind not in retry.KINDS:
        return _error(400, "bad_kind")
    if _run_active(ctx, exp["id"]):
        return _error(409, "run_active")
    if not ctx.secrets.get("openrouter"):
        return _error(400, "openrouter_key_missing")
    with ctx.app.lock:  # two presses at once must not both start
        if _run_active(ctx, exp["id"]):
            return _error(409, "run_active")
        pairs = retry.targets(ctx, ctx.app.experiment(exp["id"]), endpoint_id, kind)
        if not pairs:
            return _error(400, "nothing_to_run")
        batch_id = runner.start_batch(ctx, exp["id"], [endpoint_id], pairs=pairs, kind=kind)
        ctx.app.add_batch(exp["id"], batch_id, [endpoint_id], None)
    return 200, {"batch_id": batch_id}
