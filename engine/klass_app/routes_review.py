"""Routes for the review screen: the queue, saving a person's review and the history of one check."""
from . import review, scorecard_view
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
