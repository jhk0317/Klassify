"""What a retry runs: a model's retryable errors, or the arms it never ran."""
from . import picked, scorecard_view

KINDS = ("errors", "rest")


def _is_error(run):
    return run["status"] == "failed" or run["verdict"] in ("ERROR", None)


def targets(ctx, experiment, endpoint_id, kind):
    """{(row_id, arm_label)}: for "errors", the model's picked ERROR arms that are worth sending again (a refused request
    is not); for "rest", every arm of the set it has no picked result for. Same counts as the scorecard's `retry`."""
    chosen = picked.pick(ctx, experiment).get(endpoint_id, {})
    if kind == "errors":
        return {key for key, run in chosen.items() if _is_error(run) and picked.retryable(run)}
    if kind == "rest":
        return scorecard_view.every_pair(ctx.store) - set(chosen)
    raise ValueError("bad_kind")
