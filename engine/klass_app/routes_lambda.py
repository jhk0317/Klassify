"""Routes for Lambda servings: the Hugging Face check, the GPU table, the endpoint, servings and what the app does with
them (quit plan, power, settings), and the Lambda info experiments and the scorecard carry.

Every Lambda call lives in the LambdaManager (R-P4-6 to R-P4-8); a route keeps the manager's codes unchanged and only
chooses the status. No route calls the manager while holding ctx.app.lock or ctx.batches.cv: the manager reads
`uses()`, which reads the batch worker's state, so a store check is done first and the lock released before the call.
"""
from . import hf_check, runner
from .endpoints import is_lambda
from .lambda_manager import IMAGE, QUIT_WAIT, STEP_STATUS, VLLM_VERSION
from .probe import CONTEXT_HEADROOM_TOKENS
from .router import ROUTER

_CONFLICT = ("serving_live", "no_capacity")
_UNAVAILABLE = ("unreachable", "rate_limited", "lambda_error")
_LAUNCHING = STEP_STATUS  # a serving in one of these is still being made: ending it is a 중단, not a 끄기


def _error(status, code):
    return status, {"error": code}


def _refusal(code):
    """The status for a ValueError code of the manager: its input and state codes are 400 (R-P4-6)."""
    if code in _CONFLICT:
        return _error(409, code)
    if code == "stopping":
        return _error(503, code)
    if code in _UNAVAILABLE:
        return _error(502, code)
    return _error(400, code)


def _int(body, key):
    value = (body or {}).get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(key + "_required")
    return value


def _manager(ctx):
    return ctx.lambda_mgr


# --- the state --------------------------------------------------------------------------------------------------
@ROUTER.route("GET", "/v1/lambda")
def get_lambda(ctx, params, query, body):
    return 200, _manager(ctx).status()


@ROUTER.route("GET", "/v1/lambda/quit-plan")
def get_quit_plan(ctx, params, query, body):
    return 200, _manager(ctx).quit_plan()


@ROUTER.route("POST", "/v1/lambda/quit")
def post_quit(ctx, params, query, body):
    try:
        return 200, _manager(ctx).quit((body or {}).get("action"))
    except ValueError as e:
        return _refusal(str(e))


@ROUTER.route("POST", "/v1/lambda/power")
def post_power(ctx, params, query, body):
    try:
        return 200, _manager(ctx).power((body or {}).get("event"))
    except ValueError as e:
        return _refusal(str(e))


@ROUTER.route("POST", "/v1/lambda/settings")
def post_settings(ctx, params, query, body):
    try:
        return 200, _manager(ctx).set_settings(body or {})
    except ValueError as e:
        return _refusal(str(e))


@ROUTER.route("DELETE", "/v1/lambda/notices/{id}")
def delete_notice(ctx, params, query, body):
    try:
        _manager(ctx).dismiss(params["id"])
    except LookupError:
        return _error(404, "notice_not_found")
    return 204, None


@ROUTER.route("DELETE", "/v1/lambda/instances/{instance_id}")
def delete_instance(ctx, params, query, body):
    """An orphan of this install: an instance it tagged and no serving knows."""
    try:
        ended = _manager(ctx).terminate_orphan(params["instance_id"])
    except LookupError:
        return _error(404, "instance_not_found")
    except ValueError as e:
        return _refusal(str(e))
    return (204, None) if ended else _error(502, "terminate_failed")


# --- the check, the GPU table and the endpoint ----------------------------------------------------------------------
@ROUTER.route("POST", "/v1/lambda/check")
def post_check(ctx, params, query, body):
    """The Hugging Face check of a repository, kept in manager.checks for the endpoint and the GPU table."""
    repo = ((body or {}).get("repo") or "").strip()
    if not repo:
        raise ValueError("repo_required")
    min_context = ctx.probes.env()["longest_chars"] + CONTEXT_HEADROOM_TOKENS
    try:
        result = hf_check.check(repo, ctx.secrets.get("huggingface"), min_context=min_context)
    except hf_check.CheckError as e:
        return _error(404 if e.code == "not_found" else 502, e.code)
    _manager(ctx).checks[repo] = result
    return 200, result


def _model(config):
    """What hf_check.fit reads, from a stored endpoint row."""
    return {"weights_bytes": config["weights_bytes"], "kv_bytes_per_token": config["kv_bytes_per_token"],
            "attention_heads": config["tensor_heads"], "kv_heads": config["kv_heads"]}


@ROUTER.route("GET", "/v1/lambda/types")
def get_types(ctx, params, query, body):
    """Lambda's GPU types with whether the model fits each: of a cached check (repo, max_model_len) or of a stored
    endpoint (endpoint_id, which survives an engine restart)."""
    manager = _manager(ctx)
    if query.get("endpoint_id"):
        config = ctx.app.lambda_endpoint(query["endpoint_id"])
        if config is None:
            return _error(404, "endpoint_not_found")
        model, context, weights = _model(config), config["max_model_len"], config["weights_bytes"]
    else:
        check = manager.checks.get(query.get("repo") or "")
        if check is None:
            return _error(400, "check_first")
        try:
            context = int(query["max_model_len"]) if query.get("max_model_len") else \
                check["max_context"] or 0
        except ValueError:
            raise ValueError("max_model_len_required")
        model, weights = check, check["weights_bytes"]
    try:
        types, fetched_at = manager.instance_types()
    except ValueError as e:
        return _refusal(str(e))
    choice = hf_check.default_choice(model, types, context=context)
    prep = hf_check.prep_seconds(weights)
    out = []
    for t in types:
        verdict = hf_check.fit(model, t, context=context)
        out.append(dict(t, fit=verdict["verdict"], why=verdict["why"], prep_seconds=prep,
                        default=bool(choice) and t["name"] == choice[0]))
    return 200, {"types": out, "fetched_at": fetched_at}


@ROUTER.route("POST", "/v1/lambda/endpoints")
def post_endpoint(ctx, params, query, body):
    """The endpoint of a checked repository at a revision and a context length."""
    body = body or {}
    repo = (body.get("repo") or "").strip()
    check = _manager(ctx).checks.get(repo)
    if check is None or not check.get("sha") or check["sha"] != body.get("revision"):
        return _error(400, "check_first")
    length = _int(body, "max_model_len")
    if length < check["min_context"]:
        return _error(400, "context_too_short")
    if check["blocks"]:
        return _error(400, check["blocks"][0])
    if length > check["max_context"]:
        return _error(400, "context_too_long")
    config = {"repo": repo, "revision": check["sha"], "vllm_version": VLLM_VERSION, "image_digest": IMAGE.split("@", 1)[1],
              "dtype": check["dtype"], "max_model_len": length, "max_model_len_reduced": length < check["max_context"],
              "gpu_memory_utilization": hf_check.UTILIZATION, "tool_call_parser": body.get("tool_call_parser") or None,
              "parser_auto": bool(body.get("parser_auto")), "reasoning_parser": body.get("reasoning_parser") or None,
              "generation_config": {"mode": "auto", "defaults": check["generation_defaults"]},
              "quantization": check["quantization"], "weights_bytes": check["weights_bytes"],
              "download_bytes": check["download_bytes"], "tensor_heads": check["attention_heads"],
              "kv_bytes_per_token": check["kv_bytes_per_token"], "kv_heads": check["kv_heads"], "max_context": check["max_context"],
              "token_needed": bool(check["private"] or check["gated"])}
    return 201, ctx.app.add_lambda_endpoint(config)


# --- servings ---------------------------------------------------------------------------------------------------
def _live_view(ctx, endpoint_id):
    rows = ctx.app.servings(endpoint_id, live=True)
    return _manager(ctx).view(rows[-1]) if rows else None


@ROUTER.route("POST", "/v1/lambda/servings")
def post_serving(ctx, params, query, body):
    body = body or {}
    manager = _manager(ctx)
    endpoint_id = body.get("endpoint_id")
    endpoint = ctx.app.endpoint(endpoint_id) if endpoint_id else None
    if endpoint is None:
        return _error(404, "endpoint_not_found")
    if not is_lambda(endpoint):
        return _error(400, "not_lambda")
    if not ctx.secrets.get("lambda"):
        return _error(400, "lambda_key_missing")
    instance_type, region = body.get("instance_type"), body.get("region")
    if not instance_type or not region:
        raise ValueError("instance_type_required" if not instance_type else "region_required")
    purpose = body.get("purpose") or "connect"
    try:
        types, _ = manager.instance_types(fresh=True)  # no stock there is a 409 before anything is asked for
        kind = next((t for t in types if t["name"] == instance_type), None)
        if kind is not None and region not in kind["regions"]:
            return _error(409, "no_capacity")
        view = manager.launch(endpoint_id, instance_type=instance_type, region=region, purpose=purpose)
    except LookupError:
        return _error(404, "endpoint_not_found")
    except ValueError as e:
        if str(e) == "serving_live":
            return 409, {"error": "serving_live", "serving": _live_view(ctx, endpoint_id)}
        return _refusal(str(e))
    if purpose == "batch" and ctx.batches is not None:  # the GPU table of a batch that waits for the user: it is held
        runner.lambda_launched(ctx, endpoint_id)          # again and goes on once the serving is ready (no lock held)
    return 201, view


@ROUTER.route("POST", "/v1/lambda/servings/{id}/retry")
def post_retry(ctx, params, query, body):
    try:
        return 200, _manager(ctx).retry(params["id"])
    except LookupError:
        return _error(404, "serving_not_found")
    except ValueError as e:
        return _refusal(str(e))


@ROUTER.route("POST", "/v1/lambda/servings/{id}/keep")
def post_keep(ctx, params, query, body):
    try:
        return 200, _manager(ctx).keep(params["id"])
    except LookupError:
        return _error(404, "serving_not_found")


@ROUTER.route("DELETE", "/v1/lambda/servings/{id}")
def delete_serving(ctx, params, query, body):
    """End a serving: reason stopped while it is being made, user otherwise. 200 with the ended row; 502 terminate_failed
    with the serving (still billing as far as anyone knows, and the monitor sends the terminate again) when Lambda did
    not take it within QUIT_WAIT."""
    manager = _manager(ctx)
    row = ctx.app.serving(params["id"])
    if row is None:
        return _error(404, "serving_not_found")
    reason = "stopped" if row["status"] in _LAUNCHING else "user"
    try:
        ended = manager.terminate(params["id"], reason=reason, wait=QUIT_WAIT)
    except LookupError:
        return _error(404, "serving_not_found")
    view = manager.view(ctx.app.serving(params["id"]))
    if ended:
        return 200, {"serving": view}
    return 502, {"error": "terminate_failed", "serving": view}


# --- what experiments and the scorecard carry ------------------------------------------------------------------------
_SERVER_FIELDS = ("repo", "revision", "vllm_version", "tool_call_parser", "parser_auto", "reasoning_parser", "dtype",
                  "max_model_len", "max_model_len_reduced", "quantization")
_PREPARING = ("launching", "booting", "connecting", "preparing", "downloading", "starting", "checking")


def _state(view):
    """off, preparing, ready, idle (ready, nothing uses it, and the idle clock runs), lost, failed."""
    if view is None:
        return "off"
    s = view["state"]
    if s in _PREPARING:
        return "preparing"
    if s == "ready":
        return "idle" if view["idle_ends_at"] and not view["in_use"] else "ready"
    if s in ("failed", "stalled"):
        return "failed"
    return "off" if s in ("terminating", "ended") else "lost"  # lost, or unknown: Lambda could not be asked


def model_info(ctx, endpoint):
    """The "lambda" of an experiment's model: its server config, its serving's state, GPU and price, how long a start
    takes and how long a call took in its last full probe. None for an endpoint that is not Lambda's."""
    if not is_lambda(endpoint):
        return None
    config = ctx.app.lambda_endpoint(endpoint["id"])
    if config is None:
        return None
    manager = ctx.lambda_mgr
    view = _live_view(ctx, endpoint["id"]) if manager is not None else None  # no lock held here
    probe = ctx.app.latest_probe(endpoint["id"], status="done")
    result = (probe or {}).get("result") or {}
    full = result if result.get("total") and not result.get("quick") else {}
    info = {k: config[k] for k in _SERVER_FIELDS}
    # off: the GPU and price of the newest serving, the one a relaunch uses (R-P4-20); none at all, none shown
    rows = [] if view else ctx.app.servings(endpoint["id"])
    shown = view or (rows[-1] if rows else None)
    info.update(state=_state(view), gpu=shown["gpu"] if shown else None,
                price_cents_per_hour=shown["price_cents_per_hour"] if shown else None,
                idle_ends_at=view["idle_ends_at"] if view else None,
                prep_seconds=hf_check.prep_seconds(config["weights_bytes"]), median_seconds=full.get("median_seconds"))
    return info
