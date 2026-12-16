"""Routes for the Docker sandbox: its state, and making its images (Settings' "지금 만들기" and "중단")."""
from .router import ROUTER
from .sandbox_manager import DockerNotReady


def _error(status, code):
    return status, {"error": code}


@ROUTER.route("GET", "/v1/sandbox")
def get_sandbox(ctx, params, query, body):
    return 200, ctx.sandbox.status()


@ROUTER.route("POST", "/v1/sandbox/prepare")
def post_prepare(ctx, params, query, body):
    """202 with the state; while a prepare is building, the same state again (no second build)."""
    try:
        return 202, ctx.sandbox.prepare()
    except DockerNotReady:
        return _error(409, "docker_not_ready")


@ROUTER.route("DELETE", "/v1/sandbox/prepare")
def delete_prepare(ctx, params, query, body):
    return 200, ctx.sandbox.cancel_prepare()
