"""Which result counts for each model, row and arm: the newest finished run across an experiment's batches."""

from bench.batch import REJECT

from .runview import FINAL_RUN

ACTIVE = ("queued", "running", "paused")


def pick(ctx, experiment):
    """{endpoint_id: {(row_id, arm_label): run}}: the newest batch_results row with status done or failed, batches taken
    oldest first. A later pending, running or cancelled run never replaces it. Each run gains `batch_id` and `judged`
    (whether its batch opted in to the automatic judge)."""
    out = {m["id"]: {} for m in experiment["models"]}
    for b in ctx.app.batches(experiment["id"]):
        batch = ctx.store.batch(b["batch_id"])
        if batch is None:
            continue
        slots = batch["spec"].get("slots") or []
        judged = bool(batch["spec"].get("judge"))
        for r in ctx.store.batch_results(b["batch_id"]):
            endpoint = slots[r["slot"]]["provider"] if r["slot"] < len(slots) else None
            if r["status"] in FINAL_RUN and endpoint in out:
                out[endpoint][(r["row_id"], r["arm_label"])] = {**r, "batch_id": b["batch_id"], "judged": judged}
    return out


def finished(ctx, experiment):
    """At least one batch exists and none is queued, running or paused."""
    statuses = []
    for b in ctx.app.batches(experiment["id"]):
        batch = ctx.store.batch(b["batch_id"])
        if batch is not None:
            statuses.append(batch["status"])
    return bool(statuses) and not any(s in ACTIVE for s in statuses)


def retryable(run):
    """False only for a refused request (HTTP 400, 404, 413 or 422): sending it again changes nothing."""
    return not REJECT.search(run.get("error") or "")
