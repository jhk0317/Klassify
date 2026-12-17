"""Routes for AgentDojo: the environment (Settings' 지금 설치, 중단, 다시 설치 and 지우기) and an experiment's run (start,
pause, resume, retry errors, and the view the screens poll).

Every environment status a route serves passes through agentdojo_view.env_status, so pip's or the check's output never
carries a key out. Both the environment and the scheduler are the context's, the one of the data folder.
"""
from . import agentdojo_runs, agentdojo_view
from .agentdojo_env import EnvUnavailable
from .agentdojo_runs import ACTIVE, Refused
from .router import ROUTER

ACTIONS = ("pause", "resume", "retry_errors")


def _error(status, code):
    return status, {"error": code}


def _job_active(ctx):
    """Whether a job of any run is queued or running."""
    return any(ctx.app.agentdojo_jobs(status=status) for status in ACTIVE)


@ROUTER.route("GET", "/v1/agentdojo")
def get_env(ctx, params, query, body):
    return 200, agentdojo_view.env_status(ctx.agentdojo_env.status())


@ROUTER.route("POST", "/v1/agentdojo/install")
def post_install(ctx, params, query, body):
    """202 with the status; while an install runs, the same status again (no second install). A ready environment is
    installed again only with {"again": true}, and never while a job is queued or running on it."""
    with ctx.app.lock:
        if ctx.agentdojo_env.status()["state"] == "ready" and _job_active(ctx):
            return _error(409, "run_active")
    try:  # outside the store's lock: install() may wait for the Python version probe
        status = ctx.agentdojo_env.install(again=body.get("again") is True)
    except EnvUnavailable:
        return _error(409, "unavailable")
    return 202, agentdojo_view.env_status(status)


@ROUTER.route("DELETE", "/v1/agentdojo/install")
def delete_install(ctx, params, query, body):
    return 200, agentdojo_view.env_status(ctx.agentdojo_env.cancel())


@ROUTER.route("DELETE", "/v1/agentdojo")
def delete_env(ctx, params, query, body):
    """Remove the environment, unless a job is queued or running, or an install runs (remove() does nothing then)."""
    with ctx.app.lock:  # the scheduler starts a runner under this lock: none starts while the folder goes
        if _job_active(ctx):
            return _error(409, "run_active")
        status = ctx.agentdojo_env.remove()
    if status["state"] == "installing":
        return _error(409, "installing")
    return 200, agentdojo_view.env_status(status)


@ROUTER.route("GET", "/v1/experiments/{id}/agentdojo")
def get_agentdojo(ctx, params, query, body):
    exp = ctx.app.experiment(params["id"])
    if exp is None:
        return _error(404, "not_found")
    return 200, agentdojo_view.payload(ctx, exp)


@ROUTER.route("POST", "/v1/experiments/{id}/agentdojo")
def post_agentdojo(ctx, params, query, body):
    """Body {suites}: the experiment's models without jobs run on them (the first start fixes the run's suites)."""
    exp = ctx.app.experiment(params["id"])
    if exp is None:
        return _error(404, "not_found")
    try:
        started = agentdojo_runs.start(ctx, exp, body.get("suites"))
    except Refused as e:
        return _error(e.status, e.code)
    return 201, {"run_id": started["run_id"]}


@ROUTER.route("POST", "/v1/experiments/{id}/agentdojo/{action}")
def post_agentdojo_action(ctx, params, query, body):
    """pause, resume, or retry_errors (of one model with {endpoint_id}); 200 with the view."""
    exp = ctx.app.experiment(params["id"])
    if exp is None:
        return _error(404, "not_found")
    action = params["action"]
    if action not in ACTIONS:
        return _error(400, "bad_action")
    endpoint_id = body.get("endpoint_id")
    if endpoint_id is not None and not isinstance(endpoint_id, str):
        return _error(400, "bad_endpoint_id")
    try:
        if action == "pause":
            agentdojo_runs.pause(ctx, exp["id"])
        elif action == "resume":
            agentdojo_runs.resume(ctx, exp["id"])
        else:
            agentdojo_runs.retry_errors(ctx, exp["id"], endpoint_id)
    except Refused as e:
        return _error(e.status, e.code)
    return 200, agentdojo_view.payload(ctx, ctx.app.experiment(exp["id"]))
