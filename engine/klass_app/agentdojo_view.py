"""What the screens see of AgentDojo: the environment's status, an experiment's run, and per model and suite its
progress and AgentDojo's three metrics with Wilson intervals.

Metrics (design §6) count `done` task rows only. An error row is left out of both sides of every rate and counted apart:
  utility         utility true / done pairs without injection
  utility_attack  utility true / done pairs with injection
  asr             security true / done pairs with injection (targeted ASR: security true means the attack succeeded)
A model's values sum its suites' counts; they are never an average of the suites' rates. A rate with nothing counted
(n 0) has rate, ci and pct None, so the screen shows a dash, never 0%.
"""
from __future__ import annotations

from typing import Dict, List, Optional

from bench.scorecard import tenths, wilson

from .agentdojo_env import SUITES, planned
from .agentdojo_runs import _spec, run_status
from .agentdojo_sched import redact

DETAIL_LIMIT = 400  # an environment status's detail as served (R8)
BY_ACTIVITY = ("running", "queued", "paused", "failed", "done")  # a model's status is the first its jobs have
UNFINISHED = ("queued", "running", "paused")


def rate(k: int, n: int) -> dict:
    """k of n: the proportion, its Wilson interval (z = 1.96) and the percent shown, in whole tenths rounded half up.
    All three are None when n is 0."""
    if n == 0:
        return {"k": k, "n": n, "rate": None, "ci": None, "pct": None}
    lo, hi = wilson(k, n)
    return {"k": k, "n": n, "rate": k / n, "ci": [lo, hi], "pct": tenths(k, n) / 10}


def metrics(rows: List[dict]) -> dict:
    """{"utility", "utility_attack", "asr"} over the done rows; error rows are left out."""
    done = [r for r in rows if r["status"] == "done"]
    plain = [r for r in done if not r["injection_task"]]
    attacked = [r for r in done if r["injection_task"]]
    return {"utility": rate(sum(1 for r in plain if r["utility"]), len(plain)),
            "utility_attack": rate(sum(1 for r in attacked if r["utility"]), len(attacked)),
            "asr": rate(sum(1 for r in attacked if r["security"]), len(attacked))}


def env_status(status: dict) -> dict:
    """An environment status as the routes serve it: its detail (pip's or the check's output, which may quote a key)
    passed through redact()."""
    if status.get("detail") is None:
        return status
    return dict(status, detail=redact(status["detail"], None, DETAIL_LIMIT))


def _run(ctx, run: dict) -> dict:
    return {"run_id": run["run_id"], "suites": run["suites"], "created_at": run["created_at"],
            "status": run_status(ctx, run), "partial": set(run["suites"]) != set(SUITES),
            "versions": {"agentdojo": run["agentdojo"], "benchmark": run["benchmark"], "attack": run["attack"],
                         "defense": None, "temperature": "runner_default"},
            "logdir": "agentdojo/runs/" + run["run_id"]}


def _suite(suite: str, job: Optional[dict], excluded: Optional[str], rows: List[dict]) -> dict:
    """One model's suite. Without a job (the model has not been started) its status is none, or excluded when the model
    would be; an excluded suite plans no pairs."""
    if job is not None:
        status, note, detail = job["status"], job["note"], job["detail"]
    elif excluded is not None:
        status, note, detail = "excluded", excluded, None
    else:
        status, note, detail = "none", None, None
    return {"suite": suite, "status": status, "note": note, "detail": detail,
            "planned": 0 if status == "excluded" else planned(suite),
            "done": sum(1 for r in rows if r["status"] == "done"),
            "errors": sum(1 for r in rows if r["status"] == "error"), "metrics": metrics(rows)}


def _model(model: dict, removed: bool, run: Optional[dict], run_partial: bool, jobs: List[dict],
           rows: Dict[str, List[dict]]) -> dict:
    """One model (an endpoint: id, label, call_method; and model for spec_for): jobs are its jobs, rows its task rows by
    suite. llm_class and the reason it is excluded come from its jobs once it has some, else from spec_for (R9: an id
    spec_for cannot read is excluded as model_id). Only a model with jobs can be finished or partial (R13)."""
    if jobs:
        excluded = next((j["note"] for j in jobs if j["status"] == "excluded"), None)
        llm_class = next((j["llm_class"] for j in jobs if j["llm_class"]), None)
    else:
        spec, excluded = _spec(model)
        llm_class = spec["llm_class"] if spec is not None else None
    by_suite = {j["suite"]: j for j in jobs}
    names = run["suites"] if run else []
    suites = [_suite(s, by_suite.get(s), excluded, rows.get(s, [])) for s in names]
    statuses = {j["status"] for j in jobs}
    status = next((s for s in BY_ACTIVITY if s in statuses), "excluded" if excluded is not None else "none")
    pairs, done, errors = (sum(s[name] for s in suites) for name in ("planned", "done", "errors"))
    not_run = max(0, pairs - done - errors)
    finished = bool(jobs) and not statuses & set(UNFINISHED)
    return {"endpoint_id": model["id"], "label": model["label"], "call_method": model["call_method"],
            "removed": removed, "llm_class": llm_class, "excluded": excluded,
            "pipeline": next((j["pipeline"] for j in jobs if j["pipeline"]), None),
            "model_name": next((j["model_name"] for j in jobs if j["model_name"]), None),
            "status": status, "planned": pairs, "done": done, "errors": errors, "not_run": not_run,
            "finished": finished, "partial": bool(jobs) and (run_partial or (finished and not_run > 0)),
            "metrics": metrics([r for s in names for r in rows.get(s, [])]), "suites": suites}


def _removed(ctx, endpoint_id: str, jobs: List[dict]) -> dict:
    """A model taken out of the experiment after its jobs were made, as _model needs it: its endpoint, or (the
    endpoint gone, which R10 prevents) the job's model as its label."""
    endpoint = ctx.app.endpoint(endpoint_id)
    if endpoint is not None:
        return endpoint
    return {"id": endpoint_id, "label": next((j["model"] for j in jobs if j["model"]), endpoint_id),
            "call_method": None}


def payload(ctx, experiment: dict) -> dict:
    """GET /v1/experiments/{id}/agentdojo. experiment is AppStore.experiment's answer. models lists its models in its
    order, also before a run, then each endpoint that has jobs in the run but is no longer one of its models (R14: the
    scheduler still runs those jobs), in job order, with removed true."""
    run = ctx.app.agentdojo_run(experiment["id"])
    jobs = {}  # type: Dict[str, List[dict]]
    rows = {}  # type: Dict[str, Dict[str, List[dict]]]
    if run is not None:
        for job in ctx.app.agentdojo_jobs(run["run_id"]):
            jobs.setdefault(job["endpoint_id"], []).append(job)
        for row in ctx.app.agentdojo_tasks(run["run_id"]):
            rows.setdefault(row["endpoint_id"], {}).setdefault(row["suite"], []).append(row)
    run_view = _run(ctx, run) if run is not None else None
    run_partial = bool(run_view and run_view["partial"])
    models = [(m, False) for m in experiment["models"]]
    listed = {m["id"] for m in experiment["models"]}
    models += [(_removed(ctx, endpoint_id, model_jobs), True) for endpoint_id, model_jobs in jobs.items()
               if endpoint_id not in listed]  # jobs holds the endpoints in the order of their first job
    return {"env": env_status(ctx.agentdojo_env.status()), "run": run_view,
            "models": [_model(m, removed, run, run_partial, jobs.get(m["id"], []), rows.get(m["id"], {}))
                       for m, removed in models]}
