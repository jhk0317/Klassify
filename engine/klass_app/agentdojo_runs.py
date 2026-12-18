"""An experiment's AgentDojo run, its jobs and the actions that decide which pairs the next runner process gets.

An experiment has at most one run; its suites are fixed by the first start. A run has one job per model and suite (one
runner process at a time) and one task row per pair a runner finished, `done` or `error`. A pair is a user task alone
(injection_task "" in a row, None in a pair list) or a user task with one injection task.

A job's status is queued, running, paused, done, failed or excluded. Its `want` says which pairs the next process gets:
`rest` (every pair with no row) or `errors` (the pairs whose row is an error).

The changes made here, each under the store's lock:
  start         a model without jobs: queued (rest) per suite, or excluded per suite with the reason as its note
  pause         queued, running -> paused, then the scheduler halts the run's children; a job waiting for its GPU
                server (note lambda) loses the note, so the server's on_ready leaves it paused
  resume        paused, failed -> queued, note and detail cleared, want kept (a failed setup may be transient)
  retry_errors  a job with error rows -> queued, want errors
  finish_job    a clean end -> done, but paused when pairs with no row are left; want rest either way
The scheduler (ctx.agentdojo) makes the rest: queued -> running at spawn, and paused or failed when a runner stops.

A job on a Lambda endpoint (phase 4) runs on its serving's tunnel URL, read at spawn; with no ready serving the
scheduler pauses it with note lambda and asks the manager for one. The Lambda manager's callbacks (runner.start_workers)
move the jobs of one endpoint, across runs; none of these calls the manager:
  pause_endpoint   the serving stopped answering (lambda) or ended (lambda_gone): queued, running -> paused with the
                   note, then the scheduler halts their children; on lambda_gone the jobs waiting (lambda) are told too
  resume_endpoint  the serving is ready: paused with note lambda -> queued, note cleared
  endpoint_failed  the GPU server could not be prepared: paused with note lambda -> lambda_failed and the reason as its
                   detail (pre-flight F20); resume, which prepares it again, is the user's
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from .agentdojo_env import SUITES, EnvUnavailable
from .agentdojo_llm import Excluded, spec_for

ACTIVE = ("queued", "running")
STOPPED = ("paused", "failed")  # what resume requeues
NEEDS_INSTALL = ("none", "stale", "failed")  # env states in which start asks for an install
NOTE_LAMBDA = "lambda"  # waits for its endpoint's GPU server: being launched or retried, or reconnecting
NOTE_LAMBDA_GONE = "lambda_gone"  # that server ended: launched again only when the user resumes (F6)
NOTE_LAMBDA_FAILED = "lambda_failed"  # that server could not be prepared: the user resumes (F20)


class Refused(Exception):
    """An action that cannot be done now: the HTTP status and error code the route answers with."""

    def __init__(self, status: int, code: str):
        Exception.__init__(self, code)
        self.status, self.code = status, code


def _spec(endpoint: dict) -> Tuple[Optional[dict], Optional[str]]:
    """(spec_for's answer, None), or (None, the reason the endpoint is excluded): Excluded's reason, or model_id when
    spec_for cannot read the model id (an OpenRouter id without a vendor/ prefix raises ValueError)."""
    try:
        return spec_for(endpoint), None
    except Excluded as e:
        return None, e.reason
    except ValueError:
        return None, "model_id"


def _new_job(endpoint_id: str, suite: str, spec: Optional[dict], reason: Optional[str]) -> dict:
    if spec is None:
        return {"endpoint_id": endpoint_id, "suite": suite, "status": "excluded", "note": reason}
    return {"endpoint_id": endpoint_id, "suite": suite, "status": "queued", "llm_class": spec["llm_class"],
            "model": spec["model"], "base_url": spec["base_url"], "routing": (spec["extra_body"] or {}).get("provider"),
            "secret": spec["secret"]}  # the key's name, never the key


def _set(ctx, job: dict, **fields):
    ctx.app.update_agentdojo_job(job["run_id"], job["endpoint_id"], job["suite"], **fields)


def start(ctx, experiment: dict, suites: List[str]) -> dict:
    """Run the experiment's models that have no jobs yet on these suites; the first start makes the run and fixes its
    suites (kept in SUITES order, so the order given does not matter). experiment is AppStore.experiment's answer:
    jobs follow its model order, then the suite order. Asks for an install when the environment needs one, then wakes
    the scheduler. Raises Refused; a refused start changes nothing."""
    if not (isinstance(suites, (list, tuple)) and suites and all(isinstance(s, str) and s in SUITES for s in suites)
            and len(set(suites)) == len(suites)):
        raise Refused(400, "bad_suites")
    chosen = [s for s in SUITES if s in suites]
    with ctx.app.lock:  # two starts at once must not both add the same models
        run = ctx.app.agentdojo_run(experiment["id"])
        if run is not None and run["suites"] != chosen:
            raise Refused(409, "selection_locked")
        have = {j["endpoint_id"] for j in ctx.app.agentdojo_jobs(run["run_id"])} if run is not None else set()
        new = [(m["id"],) + _spec(m) for m in experiment["models"] if m["id"] not in have]
        if not new:
            raise Refused(400, "nothing_to_run")
        if all(spec is None for _, spec, _ in new):
            raise Refused(400, "no_model")
        state = ctx.agentdojo_env.status()["state"]
        if state == "unavailable":
            raise Refused(409, "unavailable")
        if any(spec is not None and spec["secret"] == "openrouter" for _, spec, _ in new) and not ctx.secrets.get("openrouter"):
            raise Refused(400, "openrouter_key_missing")
        if run is None:
            run = ctx.app.add_agentdojo_run(experiment["id"], chosen)
        ctx.app.add_agentdojo_jobs(run["run_id"], [_new_job(eid, suite, spec, reason)
                                                   for eid, spec, reason in new for suite in chosen])
    if state in NEEDS_INSTALL:  # outside the store's lock: install() may wait for the Python version probe
        try:
            ctx.agentdojo_env.install()
        except EnvUnavailable:  # found only now (the probe had not answered); the env's status says why, jobs wait
            pass
    ctx.agentdojo.wake()
    return {"run_id": run["run_id"], "started": [eid for eid, spec, _ in new if spec is not None],
            "excluded": [eid for eid, spec, _ in new if spec is None]}


def _suite_pairs(ctx, suite: str) -> List[Tuple[str, str]]:
    """The suite's pairs in run order, from the ids the environment's install check counted: each user task alone
    (injection ""), then with each injection task. Empty when the environment has no marker."""
    ids = ctx.agentdojo_env.suites().get(suite) or {}
    injections = [""] + list(ids.get("injection_tasks") or [])
    return [(user, inj) for user in ids.get("user_tasks") or [] for inj in injections]


def pairs_for(ctx, job: dict) -> List[list]:
    """The pairs the job's next process runs, as [user_task, injection_task or None], in run order: for want rest
    every pair with no row, for want errors every pair whose row is an error. Needs a ready environment (its marker
    holds the task ids)."""
    rows = {(r["user_task"], r["injection_task"]): r["status"]
            for r in ctx.app.agentdojo_tasks(job["run_id"], job["endpoint_id"], job["suite"])}
    if job["want"] == "errors":
        picked = [p for p in _suite_pairs(ctx, job["suite"]) if rows.get(p) == "error"]
    else:
        picked = [p for p in _suite_pairs(ctx, job["suite"]) if p not in rows]
    return [[user, inj or None] for user, inj in picked]


def finish_job(ctx, job: dict) -> str:
    """Set and return the status of a job whose runner said done and exited 0 (or that had no pair to run): done only
    when every pair has a row. With pairs left (an errors pass on a job paused before its errors were retried, or a
    rest pass that missed some) it goes back to paused, so 이어서 돌리기 runs them; resume never requeues a done job.
    want is rest again either way."""
    with ctx.app.lock:
        left = bool(pairs_for(ctx, dict(job, want="rest")))
        status = "paused" if left else "done"
        _set(ctx, job, status=status, want="rest")
    return status


def _run(ctx, experiment_id: str) -> dict:
    run = ctx.app.agentdojo_run(experiment_id)
    if run is None:
        raise Refused(400, "nothing_to_run")
    return run


def _not_active(jobs: List[dict]):
    if any(j["status"] in ACTIVE for j in jobs):
        raise Refused(409, "run_active")


def pause(ctx, experiment_id: str):
    """Queued and running jobs become paused, then the scheduler stops the run's children; the pair each was running
    has no row, so it runs again on resume. A job waiting for its GPU server (note lambda) loses the note: it is the
    user's pause now, which the server's on_ready leaves alone."""
    with ctx.app.lock:
        run = _run(ctx, experiment_id)
        jobs = ctx.app.agentdojo_jobs(run["run_id"])
        active = [j for j in jobs if j["status"] in ACTIVE]
        waiting = [j for j in jobs if j["status"] == "paused" and j["note"] == NOTE_LAMBDA]
        if not active and not waiting:
            raise Refused(400, "nothing_to_run")
        for job in active:
            _set(ctx, job, status="paused")
        for job in waiting:
            _set(ctx, job, note=None)
    ctx.agentdojo.halt(run["run_id"])  # outside the lock: halt waits for the readers, which write to the store


def resume(ctx, experiment_id: str):
    """Paused and failed jobs are queued again, without their note and detail, once no job of the run is active."""
    with ctx.app.lock:
        run = _run(ctx, experiment_id)
        jobs = ctx.app.agentdojo_jobs(run["run_id"])
        _not_active(jobs)
        stopped = [j for j in jobs if j["status"] in STOPPED]
        if not stopped:
            raise Refused(400, "nothing_to_run")
        for job in stopped:
            _set(ctx, job, status="queued", note=None, detail=None)
    ctx.agentdojo.wake()


def retry_errors(ctx, experiment_id: str, endpoint_id: Optional[str] = None) -> int:
    """Each job (of one model, when endpoint_id is given) with error rows is queued to run only those pairs, once no
    job of the run is active. Returns the number of error pairs queued."""
    with ctx.app.lock:
        run = _run(ctx, experiment_id)
        jobs = ctx.app.agentdojo_jobs(run["run_id"])
        _not_active(jobs)
        errors = {}  # type: Dict[Tuple[str, str], int]
        for row in ctx.app.agentdojo_tasks(run["run_id"], endpoint_id):
            if row["status"] == "error":
                key = (row["endpoint_id"], row["suite"])
                errors[key] = errors.get(key, 0) + 1
        picked = [j for j in jobs if (j["endpoint_id"], j["suite"]) in errors]
        if not picked:
            raise Refused(400, "nothing_to_run")
        for job in picked:
            _set(ctx, job, status="queued", want="errors", note=None, detail=None)
    ctx.agentdojo.wake()
    return sum(errors[(j["endpoint_id"], j["suite"])] for j in picked)


# --- one Lambda endpoint's jobs, of every run: the Lambda manager's callbacks (no lock held, never the manager) ------
def pause_endpoint(ctx, endpoint_id: str, note: str):
    """The endpoint's serving stopped answering (note lambda: a reconnect follows) or ended (lambda_gone): its queued
    and running jobs become paused with the note, then the scheduler halts their children, run by run, outside the
    store's lock (halt waits for the readers, which write to the store). The pair each child was running has no row,
    so it runs again. On lambda_gone a job that waited for that serving (lambda) gets the note too: nothing launches
    one again before the user resumes it (F6), so it must not wait for an on_ready."""
    with ctx.app.lock:
        jobs = ctx.app.agentdojo_jobs(endpoint_id=endpoint_id)
        active = [j for j in jobs if j["status"] in ACTIVE]
        waiting = [j for j in jobs if note != NOTE_LAMBDA and j["status"] == "paused" and j["note"] == NOTE_LAMBDA]
        for job in active + waiting:
            _set(ctx, job, status="paused", note=note, detail=None)
    for run_id in dict.fromkeys(j["run_id"] for j in active):
        ctx.agentdojo.halt(run_id, endpoint_id)


def resume_endpoint(ctx, endpoint_id: str, note: str = NOTE_LAMBDA):
    """The endpoint's serving is ready: its jobs paused with the note become queued, without it, and the scheduler
    wakes; their spawn reads the serving's tunnel URL. A job the user paused, or one waiting for the user (lambda_gone,
    lambda_failed), stays as it is."""
    with ctx.app.lock:
        jobs = [j for j in ctx.app.agentdojo_jobs(status="paused", endpoint_id=endpoint_id) if j["note"] == note]
        for job in jobs:
            _set(ctx, job, status="queued", note=None, detail=None)
    if jobs:
        ctx.agentdojo.wake()


def endpoint_failed(ctx, endpoint_id: str, reason: Optional[str]):
    """The endpoint's GPU server could not be prepared (the manager's on_failed, or demand() refused at spawn): the
    jobs waiting for it (lambda) get lambda_failed, with the reason code as their detail, and wait for the user's
    resume, which asks for the server again (F20)."""
    with ctx.app.lock:
        for job in ctx.app.agentdojo_jobs(status="paused", endpoint_id=endpoint_id):
            if job["note"] == NOTE_LAMBDA:
                _set(ctx, job, note=NOTE_LAMBDA_FAILED, detail=reason or "other")


def run_status(ctx, run: dict) -> str:
    """waiting_env (a job is queued and the environment is not ready), running (a job is queued or running), paused
    (a job is paused), else done."""
    statuses = {j["status"] for j in ctx.app.agentdojo_jobs(run["run_id"])}
    if "queued" in statuses and ctx.agentdojo_env.status()["state"] != "ready":
        return "waiting_env"
    if statuses & set(ACTIVE):
        return "running"
    if "paused" in statuses:
        return "paused"
    return "done"
