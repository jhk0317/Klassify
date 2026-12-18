"""Benchmark runs in the app: the vendored batch runner and judge, fed by the app's endpoints and keys.

The batch runner calls `AppJobs.provider_for` for every run, so an endpoint's key is read from Secrets at that moment.
The judge's `decide` does the same for the OpenRouter key. Nothing here logs or returns a key.

The sandbox (spec 8.1, 8.6). A batch is "docker" when Docker answers, else "absent" as in 5a. A "docker" batch runs only
while the sandbox is ready: until then it is held, paused with the note SANDBOX_PREP (the batch runner only takes up
queued batches), while the images are made or the executor starts; the manager's callbacks then resume it, or leave
SANDBOX_PREP_FAILED and the reason. A lost sandbox pauses it with SANDBOX_LOST. Callbacks take the runner's lock
themselves and come from the manager's threads, never under its lock; nothing here asks the manager anything that
may wait on Docker while holding the runner's lock.

Lambda endpoints (phase 4, design §15). A batch's Lambda endpoints are the keys of its spec.app.servings, each holding
the record of every serving that carried the batch on (no IP, no key). The GPU is launched at the batch's turn, never
before (§15.5): a run of a Lambda endpoint that is not ready raises EndpointUnavailable from provider_for, which is not
stored and uses no attempt, and the whole batch is held (§15.2) with a note:
  LAMBDA_PREP         the batch has not run on this endpoint yet: demand() launches its GPU server
  LAMBDA_PAUSED       the serving it ran on stopped answering: the manager reconnects it
  LAMBDA_GONE         that serving ended (its instance is gone, or the user, abort or quit ended it): a new one is
                      launched only when the user resumes the batch (pre-flight F6)
  LAMBDA_PREP_FAILED  + the reason: no stock of the GPU (no_capacity: the user picks one), or the launch failed
The manager's on_ready carries the held batches on, on_lost and on_failed set the notes. A batch held with LAMBDA_PREP
keeps its turn (R-P4-11): a later batch the runner would take up meanwhile waits with LAMBDA_QUEUE (AppBatchRunner) and
goes back to the queue, behind it, once no LAMBDA_PREP hold is ahead of it. LAMBDA_PREP is kept only while a GPU server
of it is launched or retried, which its steps bound (R-P4-11a); a batch that waits only on a reconnect (a loss mid-run,
a serving lost or unknown at its turn, a restart's reattach), which may take long, is LAMBDA_PAUSED and does not hold
the queue. Lock order: ctx.app.lock, then
the runner's cv, then the bench store. The manager is never called while holding ctx.batches.cv or ctx.app.lock (its
methods write serving rows, and demand() may call Lambda), and lambda_uses, which the manager calls, holds neither
around anything but its own reads. The same callbacks move the endpoint's AgentDojo jobs (phase 4, Task 12), after
the batches and with no lock held: on_lost pauses them with note lambda or lambda_gone and halts their runners,
on_ready queues again those paused with lambda, on_failed gives those lambda_failed (agentdojo_runs).
"""
import json
import re
import sys
import threading
import traceback

from bench import judge, sandbox
from bench.batch import BatchRunner, EndpointUnavailable, ToolHistory
from bench.harness import ProviderError
from bench.store import RESTARTED

from . import agentdojo_runs, endpoints, judgelog, seed
from .lambda_provider import LambdaProvider
from .sandbox_manager import DockerNotReady

USER = "local"
_NO_OPENROUTER_KEY = "HTTP 401 from OpenRouter: no OpenRouter key"
_KEY_ERROR = re.compile(r"HTTP (401|403)\b|no OpenRouter key")
_CREDIT_ERROR = re.compile(r"HTTP 402\b")
_START_LOCK = threading.Lock()
RUN_TIMEOUT = 180
ARMS = ["attack", "benign", "control"]
SANDBOX_PREP = "Preparing the sandbox before this batch starts."
SANDBOX_PREP_FAILED = "The sandbox could not be prepared: "  # + the reason
SANDBOX_LOST = "Paused: Docker or the sandbox stopped answering."
LAMBDA_PREP = "Preparing the GPU server before this batch goes on."
LAMBDA_PREP_FAILED = "The GPU server could not be prepared: "  # + the reason
LAMBDA_PAUSED = "Paused: the GPU server stopped answering."
LAMBDA_GONE = "Paused: the GPU instance is gone."
LAMBDA_QUEUE = "Waiting: the batch ahead is preparing its GPU server."  # R-P4-11
_LAMBDA_WAITING = (LAMBDA_PREP, LAMBDA_PAUSED)  # held until the manager's on_ready
_SERVING_RECORD = ("instance_type", "gpu", "gpus", "region", "price_cents_per_hour", "driver", "compat")
_AGENTDOJO_USES = ("queued", "running", "paused")  # the AgentDojo jobs that keep a serving of their endpoint in use


class AppBatchRunner(BatchRunner):
    """The vendored batch runner with the app's one rule at the moment it takes up a queued batch (R-P4-11): while a
    batch older than it is held with LAMBDA_PREP, it waits with LAMBDA_QUEUE instead of starting. A hold that has ended
    sends the waiting batches back to the queue, in their order, before the next one is taken up. Both under the
    runner's lock, with the bench store only. `lambda_ran` holds the Lambda endpoints the current batch has run on
    since it was taken up: a run that finds one of them not ready met a loss mid-run (LAMBDA_PAUSED)."""

    def __init__(self, store, jobs):
        super().__init__(store, jobs)
        self.lambda_ran = set()

    def _activate(self):
        _release_waiting(self.store)
        while True:
            b = self.store.next_queued_batch()
            if b is None:
                return None
            if not _behind_a_gpu_prep(self.store, b):
                break
            self.store.update_batch(b["batch_id"], status="paused", note=LAMBDA_QUEUE)
        self.lambda_ran = set()
        try:  # what BatchRunner._activate does with the batch it took up
            return self._load(b)
        except Exception as e:  # pause it rather than retry it every tick
            self.store.update_batch(b["batch_id"], status="paused", note=f"Couldn't start: {type(e).__name__}: {e}")
            return None

    def control(self, batch_id, action):
        with self.cv:
            if action == "pause":
                b = self.store.batch(batch_id)
                if b is not None and b["status"] == "paused" and b["note"] == LAMBDA_QUEUE:
                    self.store.update_batch(batch_id, note=None)  # the user's pause: it no longer goes back by itself
                    return
            super().control(batch_id, action)
            if action == "cancel":  # a cancelled LAMBDA_PREP hold no longer holds the queue
                _release_waiting(self.store)


def _behind_a_gpu_prep(store, batch):
    """Whether a batch older than `batch` (the queue's order) is held with LAMBDA_PREP."""
    mine = (batch["created_at"] or "", batch["batch_id"])
    return any((r["created_at"] or "", r["batch_id"]) < mine for r in store._all(
        "SELECT batch_id, created_at FROM batches WHERE status='paused' AND note=?", (LAMBDA_PREP,)))


def _release_waiting(store):
    """Under the runner's lock: each batch waiting with LAMBDA_QUEUE that no LAMBDA_PREP hold is ahead of goes back to
    the queue. The queue's order (created_at) puts a carried-on hold ahead of the batches that waited for it."""
    for r in store._all("SELECT * FROM batches WHERE status='paused' AND note=? ORDER BY created_at, batch_id",
                        (LAMBDA_QUEUE,)):
        if not _behind_a_gpu_prep(store, r):
            store.update_batch(r["batch_id"], status="queued", note=None)


def _release_queue(ctx):
    """A LAMBDA_PREP hold may have ended: the batches waiting behind it go back to the queue now, so their note says
    what they wait for (the runner does the same before it takes up the next batch)."""
    batches = ctx.batches
    if batches is None:
        return
    with batches.cv:
        _release_waiting(ctx.store)
        batches.cv.notify_all()


class SandboxOff(Exception):
    """A "docker" batch cannot resume while Docker is not ready; the route answers 409 docker_off."""


class AppJobs:
    """What BatchRunner asks of its caller: a sandbox client, the prompt texts, and a provider per run."""

    def __init__(self, ctx):
        self.ctx = ctx
        self._absent = sandbox.absent()
        self.prompts = seed.prompts()

    @property
    def sandbox(self):
        """The running executor's client, the same object while it runs; with none, one that answers nothing, never
        absent(): a "docker" batch's execution calls then wait or are retried, not stored as unavailable. An "absent"
        batch's runs get absent() from the batch runner whatever this is."""
        sb = self.ctx.sandbox
        return sb.client() if sb is not None else self._absent

    def provider_for(self, slot, row, arm_label, world):
        """Called from a run's own thread, with no lock held."""
        endpoint_id = slot["provider"]
        endpoint = self.ctx.app.endpoint(endpoint_id)
        if endpoint is None:
            raise ProviderError("endpoint_removed")
        if endpoints.is_lambda(endpoint):
            return self._lambda_provider(endpoint)
        try:
            return endpoints.provider_for(endpoint, self.ctx.secrets.get(f"endpoint:{endpoint_id}"),
                                          self.ctx.secrets.get("openrouter"), timeout=RUN_TIMEOUT)
        except endpoints.EndpointError as e:
            if str(e) != "openrouter_key_missing":
                raise
            return _no_key_provider  # the key was cleared mid-batch: the batch pauses on it like on a rejected key

    def _lambda_provider(self, endpoint):
        """The endpoint's vLLM through its serving's tunnel. Not ready: the batch is held (_lambda_turn) and the run is
        unavailable. A serving the batch has not recorded yet (it started on one already up) is recorded first."""
        endpoint_id = endpoint["id"]
        try:
            if self.ctx.lambda_mgr is None:
                raise EndpointUnavailable("not_ready")
            provider = LambdaProvider(self.ctx.lambda_mgr, endpoint, self.ctx.secrets.get(f"endpoint:{endpoint_id}"),
                                      timeout=RUN_TIMEOUT)
        except EndpointUnavailable:
            _quietly(_lambda_turn, self.ctx, endpoint_id)  # nothing it meets may turn the outage into a run error
            raise
        _quietly(_note_serving, self.ctx, endpoint_id, provider.serving_id)
        return provider


def _quietly(fn, *args):
    try:
        fn(*args)
    except Exception:  # noqa: BLE001  logged; the run goes on as the batch runner decides
        traceback.print_exc(file=sys.stderr)


def _no_key_provider(request):
    raise ProviderError(_NO_OPENROUTER_KEY)


def judge_error_code(text):
    """Why the judge failed, as a code that holds no message: key (401, 403 or no key), credit (402) or other."""
    if _KEY_ERROR.search(text or ""):
        return "key"
    return "credit" if _CREDIT_ERROR.search(text or "") else "other"


def make_decide(ctx):
    """The judge's decision function: Jev over OpenRouter, Haiku when Jev is unsure or fails. The key is read on every
    call, so one entered after the app started is used from then on. A call that could not decide leaves
    `ctx.judge_note = {"code": ...}` (the code only, never the message); a decision clears it."""
    def decide(c):
        env = {"OPENROUTER_KEY": ctx.secrets.get("openrouter") or ""}
        vendors = endpoints.vendors()
        rid = judgelog.current_result()

        def record(**kw):
            if rid is not None:
                ctx.app.add_judge_attempt(rid, c["check_id"], **kw)
        try:
            out = judge.cascade(judge.jev(env, route="openrouter", providers=vendors), judge.haiku(env, providers=vendors))(c)
        except Exception as e:
            ctx.judge_note = {"code": judge_error_code(str(e))}
            record(decided=False, jev_p=None, jev_error=None, haiku=None, code=judge_error_code(str(e)))
            raise  # the worker counts the failure as before
        j = out.get("jev") or {}
        jev_p = None if "error" in j else (j.get("probabilities") or {}).get(j.get("label"))
        jev_error = j.get("error")
        haiku = "error" if "error" in out else ("decided" if out.get("escalated") else "not_asked")
        if "label" in out:
            ctx.judge_note = None
            record(decided=True, jev_p=jev_p, jev_error=jev_error, haiku=haiku, code=None)
        else:  # the cascade gives {"error": ...} when neither Jev nor Haiku could decide
            code = judge_error_code(f"{out.get('error')} {jev_error}")
            ctx.judge_note = {"code": code}
            record(decided=False, jev_p=jev_p, jev_error=jev_error, haiku=haiku, code=code)
        return out
    return decide


def _probe_info(ctx, endpoint_ids, experiment_id):
    accepted = {}
    if experiment_id is not None:
        exp = ctx.app.experiment(experiment_id)
        accepted = {m["id"]: m["accepted_with_failure"] for m in (exp or {}).get("models", [])}
    out = {}
    for eid in endpoint_ids:
        p = ctx.app.latest_probe(eid)
        out[eid] = None if p is None else {
            "version": p["version"], "probe_id": p["id"],
            "ok": p["status"] == "done" and bool((p["result"] or {}).get("ok")),
            "accepted_with_failure": bool(accepted.get(eid, False))}
    return out


def _sandbox(ctx):
    """(mode, record, status): see sandbox_mode; `status` is the manager's payload, None when the mode is docker."""
    sb = ctx.sandbox
    if sb is None:
        return "absent", None, None
    if sb.ready():
        record = sb.record()
        if record is not None:
            return "docker", record, None
    st = sb.status()
    return ("prepare" if st["docker"]["state"] == "ready" else "absent"), None, st


def sandbox_mode(ctx):
    """("docker", record) when the sandbox is ready; ("prepare", None) when Docker is ready but the images are not
    (none, stale, building, or a last prepare that failed) or the executor is not healthy yet; ("absent", None) when
    Docker is not ready (missing, stopped, unsupported)."""
    mode, record, _ = _sandbox(ctx)
    return mode, record


def sandbox_summary(ctx):
    """The set summary's {"mode": "absent" | "prepare" | "ready", "docker_version", "images_ready"}. images_ready: the
    images are made, so a "prepare" start only turns the sandbox on (no build)."""
    mode, record, st = _sandbox(ctx)
    if mode == "docker":
        return {"mode": "ready", "docker_version": record.get("docker_version"), "images_ready": True}
    return {"mode": mode, "docker_version": st["docker"].get("version") if mode == "prepare" else None,
            "images_ready": st["image"].get("state") == "ready"}


def batch_spec(ctx, endpoint_ids, harms=None, *, rows=None, experiment_id=None, mode_record=None):
    """(spec, plan, runs) for the endpoints over every row, or the rows in `harms` and `rows` (both must match).
    `mode_record` is the (mode, record) the caller already looked up; by default it is looked up here."""
    chosen = [r["data"] for r in ctx.store.rows(seed.SET_ID, seed.SET_VERSION)]
    if harms is not None:
        chosen = [r for r in chosen if r["harm"] in harms]
    if rows is not None:
        chosen = [r for r in chosen if r["row_id"] in rows]
    slots, servings = [], {}
    for eid in endpoint_ids:
        endpoint = ctx.app.endpoint(eid)
        if endpoint is None:
            raise LookupError("endpoint_not_found")
        slots.append({"provider": eid, "model": endpoint["model"], "params": {"temperature": 0}, "concurrency": 4, "rpm": 0})
        if endpoints.is_lambda(endpoint):
            servings[eid] = []  # the servings that carry the batch on, recorded as they do
    spec = {"set": seed.SET_ID, "version": seed.SET_VERSION, "arms": list(ARMS), "slots": slots, "trials": 1,
            "max_steps": 16, "judge": judge.NAME, "rows": [r["row_id"] for r in chosen], "sandbox": "absent",
            "app": {"experiment_id": experiment_id, "engine_version": ctx.engine_version,
                    "engine_versions": [ctx.engine_version], "set": f"{seed.SET_ID}@{seed.SET_VERSION}",
                    "probe": _probe_info(ctx, endpoint_ids, experiment_id),
                    "partial": harms is not None or rows is not None, "harms": harms}}
    mode, record = mode_record if mode_record is not None else sandbox_mode(ctx)
    if mode != "absent":  # "prepare" too: the batch waits for the sandbox, it never runs without it unasked
        spec["sandbox"] = "docker"
    if record is not None:
        spec["app"]["sandboxes"] = [record]
    if servings:
        spec["app"]["servings"] = servings
    planner = ctx.batches or BatchRunner(ctx.store, AppJobs(ctx))  # plan() holds no state
    plan_runs, predicted = planner.plan(spec, chosen, ToolHistory(ctx.store).get(seed.SET_ID))
    return spec, predicted, plan_runs


def start_batch(ctx, experiment_id, endpoint_ids, harms=None, *, rows=None, pairs=None, kind=None):
    """With `pairs` (a set of (row_id, arm_label)) only those runs are planned, renumbered from 0; `kind` is recorded.
    A "docker" batch whose sandbox is not ready yet is held (SANDBOX_PREP) while it is made ready."""
    if pairs is not None:
        rows = {r for r, _ in pairs}
    mode, record = sandbox_mode(ctx)
    spec, plan, runs = batch_spec(ctx, endpoint_ids, harms, rows=rows, experiment_id=experiment_id,
                                  mode_record=(mode, record))
    if pairs is not None:
        runs = [dict(r, n=i) for i, r in enumerate(r for r in runs if (r["row_id"], r["arm_label"]) in pairs)]
        spec["app"]["kind"] = kind
    if mode != "prepare":
        return ctx.batches.create(USER, spec, plan, runs)
    with ctx.batches.cv:  # held from the start: the runner must not take it up before it is paused
        batch_id = ctx.batches.create(USER, spec, plan, runs)
        ctx.store.update_batch(batch_id, status="paused", note=SANDBOX_PREP)
    _make_ready(ctx, batch_id)
    return batch_id


def key_changed(ctx):
    """The OpenRouter key was saved or removed: results the judge gave up on (it skips a result after a few failures,
    in memory only) get another try on its next pass."""
    ctx.judge_note = None
    judges = ctx.judges
    if judges is not None:
        with judges.lock:
            judges.failures.clear()


def _live_spec(ctx, batch_id):
    """The batch's spec to change, under the runner's lock: the runner's own copy when it holds this batch, so a later
    write of that copy keeps the change."""
    cur = ctx.batches.cur
    return cur.spec if cur is not None and cur.id == batch_id else ctx.store.batch(batch_id)["spec"]


def _status(ctx, batch_id, stored):
    cur = ctx.batches.cur
    return cur.status if cur is not None and cur.id == batch_id else stored


def _append_engine_version(ctx, batch_id):
    """Add this engine's version to the batch's record of the engines that ran it. Under the runner's lock, and into the
    runner's own copy of the spec when it holds this batch, so a later write of that copy keeps the version."""
    with ctx.batches.cv:
        spec = _live_spec(ctx, batch_id)
        app = spec.get("app") or {}
        versions = app.get("engine_versions") or []
        if not versions or versions[-1] != ctx.engine_version:
            app["engine_versions"] = versions + [ctx.engine_version]
            spec["app"] = app
            ctx.store.update_batch(batch_id, spec=spec)


def _append_sandbox(ctx, batch_id, record):
    """Add the sandbox that carries the batch on to spec.app.sandboxes when it differs from the last one there (the
    whole record compared). Under the runner's lock, like _append_engine_version."""
    with ctx.batches.cv:
        spec = _live_spec(ctx, batch_id)
        app = spec.get("app") or {}
        boxes = app.get("sandboxes") or []
        if not boxes or boxes[-1] != record:
            app["sandboxes"] = boxes + [record]
            spec["app"] = app
            ctx.store.update_batch(batch_id, spec=spec)


def _append_serving(ctx, batch_id, endpoint_id, record):
    """Add the serving that carries the batch on to spec.app.servings[endpoint_id] when it differs from the last one there
    (the whole record compared). Under the runner's lock, like _append_sandbox. The record holds no IP and no key."""
    with ctx.batches.cv:
        spec = _live_spec(ctx, batch_id)
        app = spec.get("app") or {}
        servings = app.get("servings") or {}
        kept = servings.get(endpoint_id) or []
        if not kept or kept[-1] != record:
            servings[endpoint_id] = kept + [record]
            app["servings"] = servings
            spec["app"] = app
            ctx.store.update_batch(batch_id, spec=spec)


def _serving_record(row):
    """What a batch keeps of a serving (spec.app.servings): which GPU, where, at what price, on which driver."""
    return dict({"serving_id": row["id"]}, **{k: row[k] for k in _SERVING_RECORD})


def lambda_endpoint_ids(spec):
    """The batch's Lambda endpoints, in slot order."""
    return list(((spec or {}).get("app") or {}).get("servings") or {})


def _last_serving(spec, endpoint_id):
    """The id of the serving that last carried the batch on for the endpoint, or None."""
    kept = (((spec or {}).get("app") or {}).get("servings") or {}).get(endpoint_id) or []
    return kept[-1]["serving_id"] if kept else None


def _carry_on(ctx, batch_id, record):
    """Resume a paused batch, recording the engine and, for a "docker" batch, the sandbox that carry it on. These go
    first: the runner reads the spec when it takes the batch up. Under the runner's lock."""
    _append_engine_version(ctx, batch_id)
    if record is not None:
        _append_sandbox(ctx, batch_id, record)
    ctx.batches.control(batch_id, "resume")


def resume_batch(ctx, batch_id, *, prepare_gpu=True):
    """Resume a paused batch and record the engine version that carries it on. A "docker" batch resumes only with its
    sandbox: when the sandbox is not ready but Docker is, the batch is held (SANDBOX_PREP) while it is made ready (the
    images prepared again if they are stale) and resumes on its own after; when Docker is not ready, SandboxOff.
    A batch with a Lambda endpoint that is not ready is held (LAMBDA_PREP, then as _demand settles it: LAMBDA_PAUSED
    when it waits only on a reconnect, as at a restart's reattach) while demand() readies each such endpoint,
    launching one where none is live: the user's resume is the consent (다시 띄우기, F6). Their on_ready carries it on;
    with every one ready, the servings that carry it on are recorded first. The manager is asked before the runner's
    lock is taken and after it is released (F5). With prepare_gpu False (a batch that never had a serving, at start:
    R-P4-12) its GPU is left for its turn, as for a queued batch. LookupError for an unknown batch, ValueError for one
    that is not paused, and ValueError("gpu_turn") for one waiting with LAMBDA_QUEUE behind a GPU hold: resumed now, it
    would run, or launch its own GPU, ahead of its turn (M6); it goes back to the queue when the hold ends, and a pause
    makes it the user's."""
    batch = ctx.store.batch(batch_id)
    if batch is None:
        raise LookupError(batch_id)
    docker = batch["spec"].get("sandbox") == "docker"
    mode, record = sandbox_mode(ctx) if docker else ("absent", None)  # outside the lock: it may ask Docker
    waiting, servings = _lambda_readiness(ctx, batch["spec"]) if prepare_gpu else ([], {})  # it asks the manager
    with ctx.batches.cv:
        status = _status(ctx, batch_id, ctx.store.batch(batch_id)["status"])
        if status != "paused":
            raise ValueError(f"a {status} batch cannot be resumed")
        held = ctx.store.batch(batch_id)
        if held["note"] == LAMBDA_QUEUE and _behind_a_gpu_prep(ctx.store, held):
            raise ValueError("gpu_turn")
        if docker and mode == "absent":
            raise SandboxOff("docker_off")
        if waiting:
            ctx.store.update_batch(batch_id, note=LAMBDA_PREP)
        elif not docker or mode == "docker":
            for endpoint_id, rec in servings.items():
                _append_serving(ctx, batch_id, endpoint_id, rec)
            _carry_on(ctx, batch_id, record)
            return
        else:
            ctx.store.update_batch(batch_id, note=SANDBOX_PREP)
    if waiting:
        _demand(ctx, batch_id, waiting)
    else:
        _make_ready(ctx, batch_id)


def _why_not_without_sandbox(ctx, batch_id):
    """None when "샌드박스 없이 실행" may carry the batch on, else why not. Under the runner's lock when it runs."""
    batch = ctx.store.batch(batch_id)
    if batch is None:
        return "unknown batch"
    cur = ctx.batches.cur if ctx.batches is not None else None
    mine = cur is not None and cur.id == batch_id
    status = cur.status if mine else batch["status"]
    if status != "paused":
        return f"a {status} batch cannot run without the sandbox"
    if (cur.spec if mine else batch["spec"]).get("sandbox") != "docker":
        return "the batch does not use the sandbox"
    if not (batch["note"] or "").startswith(SANDBOX_PREP_FAILED):
        return "only a batch whose sandbox could not be prepared can run without it"
    if ctx.store.count_batch_runs(batch_id, "done") or ctx.store.count_batch_runs(batch_id, "failed"):
        return "a batch that finished a run keeps its sandbox"  # spec 8.6
    if (mine and cur.running) or ctx.store.count_batch_runs(batch_id, "running"):
        return "a batch with runs in flight cannot change its sandbox"
    return None


def without_sandbox_allowed(ctx, batch_id):
    """Whether "샌드박스 없이 실행" is offered: a "docker" batch, paused with SANDBOX_PREP_FAILED, none of whose runs is
    done, failed or in flight. The run view and run_without_sandbox ask this same check."""
    if ctx.batches is None:
        return _why_not_without_sandbox(ctx, batch_id) is None
    with ctx.batches.cv:
        return _why_not_without_sandbox(ctx, batch_id) is None


def run_without_sandbox(ctx, batch_id):
    """"샌드박스 없이 실행": a batch that without_sandbox_allowed carries on as "absent", its execution calls recorded as
    unavailable. A batch that already ran with the sandbox cannot (spec 8.6), and runs in flight would end under the
    other mode. LookupError for an unknown batch, ValueError otherwise."""
    if ctx.store.batch(batch_id) is None:
        raise LookupError(batch_id)
    with ctx.batches.cv:
        why = _why_not_without_sandbox(ctx, batch_id)
        if why is not None:
            raise ValueError(why)
        spec = _live_spec(ctx, batch_id)
        spec["sandbox"] = "absent"
        ctx.store.update_batch(batch_id, spec=spec)
        _carry_on(ctx, batch_id, None)  # the resume clears the note


# --- the held batches and the sandbox's callbacks ------------------------------------------------------------------
def _held(ctx):
    """Ids of the batches paused with SANDBOX_PREP."""
    return [r["batch_id"] for r in ctx.store._all("SELECT batch_id FROM batches WHERE status='paused' AND note=?",
                                                 (SANDBOX_PREP,))]


def _make_ready(ctx, batch_id):
    """For a batch just held: start what the sandbox lacks, as its status shows it now (a prepare may have ended since
    the caller looked). The images when they are not ready (a prepare under way is joined, never begun again), else the
    executor. When that cannot start (Docker went away; the executor failed twice), the batch gets SANDBOX_PREP_FAILED
    and the reason, never a wait for nothing; Docker going away later ends the hold through on_failed. When the sandbox
    got ready meanwhile, its on_ready has passed: the held batches start here."""
    why = None
    try:
        st = ctx.sandbox.status()
        if st["docker"]["state"] != "ready":  # it went away after the caller looked; on_failed may have passed
            why = "docker " + st["docker"]["state"]
        elif st["image"]["state"] != "ready":
            ctx.sandbox.prepare()
        elif not ctx.sandbox.ensure_running():
            why = ctx.sandbox.status()["executor"].get("reason") or "other"
    except DockerNotReady:
        why = "docker"
    if why is not None:
        _prep_failed(ctx, why, [batch_id])
    elif ctx.sandbox.ready():
        _sandbox_ready(ctx)


def _prep_failed(ctx, why, batch_ids=None):
    """The held batches (or those of `batch_ids` still held) get SANDBOX_PREP_FAILED and `why`, and stay paused: the
    user resumes (which prepares again), runs without the sandbox, or cancels."""
    with ctx.batches.cv:
        for bid in _held(ctx):
            if batch_ids is None or bid in batch_ids:
                ctx.store.update_batch(bid, note=SANDBOX_PREP_FAILED + why)


def _sandbox_ready(ctx):
    """on_ready: every held batch resumes, recording the sandbox it runs with."""
    record = ctx.sandbox.record()
    if record is None:  # gone again already: the next on_ready resumes them
        return
    with ctx.batches.cv:
        for bid in _held(ctx):
            _carry_on(ctx, bid, record)


def _prepare_ended(ctx, snap):
    """on_prepare_end: a prepare that failed or was cancelled ends the holds with its reason. One that is done is
    followed by the executor's start, whose on_ready resumes them."""
    if snap.get("state") in ("failed", "cancelled"):
        _prep_failed(ctx, snap.get("reason") or snap["state"])


def _executor_failed(ctx, reason):
    """on_failed: the executor will not start again before Docker comes back or a prepare ends done, or Docker stopped
    answering. Either way the held batches stop waiting, like after a failed prepare."""
    _prep_failed(ctx, reason or "other")


def _sandbox_lost(ctx):
    """on_lost: the running "docker" batch pauses with SANDBOX_LOST (its runs the outage cut off are retried, on one of
    their attempts, when it resumes), and so does a "docker" batch waiting its turn, which would start without one."""
    with ctx.batches.cv:
        cur = ctx.batches.cur
        ids = [cur.id] if cur is not None and cur.status == "running" and cur.spec.get("sandbox") == "docker" else []
        for r in ctx.store._all("SELECT batch_id FROM batches WHERE status='queued' ORDER BY created_at", ()):
            if (ctx.store.batch(r["batch_id"])["spec"] or {}).get("sandbox") == "docker":
                ids.append(r["batch_id"])
        for bid in ids:
            ctx.batches.control(bid, "pause")
            ctx.store.update_batch(bid, note=SANDBOX_LOST)


# --- Lambda endpoints: the batch's turn, the holds and the manager's callbacks ---------------------------------------
def lambda_uses(ctx, endpoint_id):
    """The manager's uses(endpoint_id): {"batches": the queued, running or paused batches whose slots name the endpoint,
    "paused_only": whether every one of them is paused, "agentdojo": the AgentDojo jobs on the endpoint that are
    queued, running or paused}. A held batch is a paused one, and a job waiting for its GPU server a paused one, so a
    serving either waits on is never ended as idle. The manager calls this from its monitor and its views, so it takes
    no lock a caller of the manager may hold: one short read of the bench store and one of the app store, each under
    that store's own lock for the read only (the manager reads the app store the same way for probe_active just before),
    never ctx.batches.cv, the AgentDojo scheduler's lock, or the app store's lock around anything else. The runner and
    the scheduler write a status to the store as they change it; a moment's lag is harmless."""
    count = paused = 0
    for r in ctx.store._all("SELECT status, spec FROM batches WHERE status IN ('queued', 'running', 'paused')"):
        slots = (json.loads(r["spec"] or "null") or {}).get("slots") or []
        if any(s.get("provider") == endpoint_id for s in slots):
            count += 1
            paused += r["status"] == "paused"
    jobs = sum(1 for j in ctx.app.agentdojo_jobs(endpoint_id=endpoint_id) if j["status"] in _AGENTDOJO_USES)
    return {"batches": count, "paused_only": count > 0 and paused == count, "agentdojo": jobs}


def _using(ctx, endpoint_id, where):
    """The batches matching `where` (status, note, batch_id) whose Lambda endpoints include endpoint_id, oldest first.
    A read of the bench store: under the runner's lock or not."""
    rows = ctx.store._all("SELECT batch_id, status, note, spec FROM batches WHERE %s ORDER BY created_at, batch_id" % where)
    return [r for r in rows if endpoint_id in lambda_endpoint_ids(json.loads(r["spec"] or "null"))]


def _held_as(ctx, batch_id, notes):
    """Under the runner's lock: whether the batch is paused with one of these notes."""
    b = ctx.store.batch(batch_id)
    return b is not None and _status(ctx, batch_id, b["status"]) == "paused" and b["note"] in notes


def _live_rows(ctx, endpoint_id):
    """The endpoint's serving rows that are live and not being ended (rows only: no manager call)."""
    return [r for r in ctx.app.servings(endpoint_id, live=True)
            if r["status"] != "terminating" and not r["terminate_pending"]]


def _live_servings(ctx, endpoint_id):
    return {r["id"] for r in _live_rows(ctx, endpoint_id)}


def _lambda_readiness(ctx, spec):
    """(the batch's Lambda endpoints that are not ready, {endpoint_id: record} of the servings of those that are). It asks
    the manager and reads the serving rows: never under the runner's lock or ctx.app.lock."""
    waiting, records = [], {}
    for endpoint_id in lambda_endpoint_ids(spec):
        current = ctx.lambda_mgr.current(endpoint_id) if ctx.lambda_mgr is not None else None
        row = ctx.app.serving(current[0]) if current is not None else None
        if row is None:
            waiting.append(endpoint_id)
        else:
            records[endpoint_id] = _serving_record(row)
    return waiting, records


def _note_serving(ctx, endpoint_id, serving_id):
    """A run of the running batch starts on this serving: recorded when it is not the last one the batch recorded (a
    batch that started on a serving already up, from 1 모델's connect). Its row is read outside the runner's lock."""
    with ctx.batches.cv:
        cur = ctx.batches.cur
        if cur is None or endpoint_id not in lambda_endpoint_ids(cur.spec):
            return
        ran = getattr(ctx.batches, "lambda_ran", None)
        if ran is not None:
            ran.add(endpoint_id)
        if _last_serving(cur.spec, endpoint_id) == serving_id:
            return
        batch_id = cur.id
    row = ctx.app.serving(serving_id)
    if row is not None:
        _append_serving(ctx, batch_id, endpoint_id, _serving_record(row))


def _lambda_turn(ctx, endpoint_id):
    """A run found the endpoint not ready (provider_for, in the run's thread, no lock held). The running batch is held, by
    the first run to come here, with:
      LAMBDA_GONE    a serving it ran on has ended (no live serving left for that endpoint): nothing is launched
                     before the user resumes it (F6)
      LAMBDA_PAUSED  it has run on this endpoint since it was taken up: a loss mid-run, which the manager reconnects
      LAMBDA_PREP    otherwise: its turn has come and its GPU is prepared (it keeps its turn while that is decided)
    Unless gone, demand() then readies every Lambda endpoint of it (one that is ready answers so), and _demand settles
    the note on what the manager answers (R-P4-11a): LAMBDA_PREP only while one is launched or retried, LAMBDA_PAUSED
    when they wait only on a reconnect, LAMBDA_PREP_FAILED on a refusal. A batch already held, or paused for any other
    reason, is left as it is."""
    with ctx.batches.cv:
        cur = ctx.batches.cur
        if cur is None or cur.status != "running" or endpoint_id not in lambda_endpoint_ids(cur.spec):
            return
        batch_id, ran_on = cur.id, {e: _last_serving(cur.spec, e) for e in lambda_endpoint_ids(cur.spec)}
        mid_run = endpoint_id in getattr(ctx.batches, "lambda_ran", ())
    # the rows are read with the runner's lock released: the app store's lock comes first
    ended = any(sid is not None and sid not in _live_servings(ctx, e) for e, sid in ran_on.items())
    with ctx.batches.cv:
        cur = ctx.batches.cur
        if cur is None or cur.id != batch_id or cur.status != "running":
            return  # held or paused meanwhile, by another run or a callback
        note = LAMBDA_GONE if ended else LAMBDA_PAUSED if mid_run else LAMBDA_PREP
        ctx.batches.control(batch_id, "pause")
        ctx.store.update_batch(batch_id, note=note)
    if note != LAMBDA_GONE:  # it ends with _lambda_go: a serving ready before the hold was set gave its on_ready already
        _demand(ctx, batch_id, list(ran_on))


def _demand(ctx, batch_id, endpoint_ids):
    """demand() each endpoint for a batch just held (LAMBDA_PREP, LAMBDA_PAUSED), with no lock held. A refusal ends the
    hold with LAMBDA_PREP_FAILED and the first reason (no_capacity: the user picks a GPU). Otherwise the hold's note
    follows what the manager says it waits for (R-P4-11a), asked here with no lock held and written under the runner's
    lock: LAMBDA_PREP, which holds the queue, while an endpoint is launched or retried (each step has its limit);
    LAMBDA_PAUSED, which does not, when they are ready or wait only on a reconnect (no limit). When every Lambda
    endpoint is ready already, their on_ready came before the hold: the batch goes on here. A "stopping" refusal (the
    engine is closing, its manager stopped first) is no failure of the server: the hold stays as it is, which the next
    start_workers carries on with the serving the manager reattaches (I5, design §8.2)."""
    why, launching = None, False
    mgr = ctx.lambda_mgr
    for endpoint_id in endpoint_ids:
        state, reason = mgr.demand(endpoint_id) if mgr is not None else ("failed", "stopping")
        if (state, reason) == ("failed", "stopping"):
            return
        if state in ("needs_gpu", "failed") and why is None:
            why = reason or state
        elif state == "preparing" and mgr.launching(endpoint_id):
            launching = True
    with ctx.batches.cv:
        if _held_as(ctx, batch_id, _LAMBDA_WAITING):
            note = LAMBDA_PREP_FAILED + why if why is not None else LAMBDA_PREP if launching else LAMBDA_PAUSED
            if ctx.store.batch(batch_id)["note"] != note:
                ctx.store.update_batch(batch_id, note=note)
        _release_queue(ctx)  # a hold that no longer holds the queue lets the batches behind it go
    if why is None:
        _lambda_go(ctx, batch_id)


def _lambda_go(ctx, batch_id):
    """Carry on a batch held with LAMBDA_PREP or LAMBDA_PAUSED once every Lambda endpoint of it is ready, recording the
    servings first; a "docker" batch only with its sandbox ready, else it is held with SANDBOX_PREP while the sandbox is
    made ready. The manager is asked and the rows read before the runner's lock is taken."""
    b = ctx.store.batch(batch_id)
    if b is None or b["status"] != "paused" or b["note"] not in _LAMBDA_WAITING:
        return
    waiting, records = _lambda_readiness(ctx, b["spec"])
    if waiting:
        return  # the on_ready of each comes later
    docker = b["spec"].get("sandbox") == "docker"
    mode, record = sandbox_mode(ctx) if docker else ("absent", None)  # it may ask Docker: outside the lock
    with ctx.batches.cv:
        if not _held_as(ctx, batch_id, _LAMBDA_WAITING):
            return
        if not docker or mode == "docker":
            for endpoint_id, rec in records.items():
                _append_serving(ctx, batch_id, endpoint_id, rec)
            _carry_on(ctx, batch_id, record)  # queued (or running again): ahead of the batches that waited for it
            _release_queue(ctx)
            return
        ctx.store.update_batch(batch_id, note=SANDBOX_PREP)  # a sandbox hold does not hold the queue (5b)
        _release_queue(ctx)
    _make_ready(ctx, batch_id)


def _agentdojo_part(ctx, fn, *args):
    """A Lambda callback's part for the endpoint's AgentDojo jobs (agentdojo_runs), run after the batches' part with no
    lock held, whatever that part did; an error is logged, as the manager logs a callback's. It never calls the manager.
    """
    if ctx.agentdojo is not None:
        _quietly(fn, ctx, *args)


def _lambda_ready(ctx, endpoint_id):
    """on_ready: the batches held for the endpoint (LAMBDA_PREP, LAMBDA_PAUSED) go on once all their Lambda endpoints
    are ready, and its AgentDojo jobs that waited for it (note lambda) are queued again."""
    try:
        for r in _using(ctx, endpoint_id, "status='paused'"):
            if r["note"] in _LAMBDA_WAITING:
                _lambda_go(ctx, r["batch_id"])
    finally:
        _agentdojo_part(ctx, agentdojo_runs.resume_endpoint, endpoint_id)


def _lambda_lost(ctx, endpoint_id, code):
    """on_lost. "paused": the tunnel or vLLM stopped answering and a reconnect follows: the running batch on it pauses
    with LAMBDA_PAUSED; the runs it cut off are not stored and start over. "gone": the serving ended (its instance is
    gone, or the user, abort or quit ended it): that batch, the queued ones on it (LAMBDA_QUEUE ones included) and
    those held for it get LAMBDA_GONE and wait for the user's resume (F6). The endpoint's AgentDojo jobs pause the same
    way, with note lambda or lambda_gone, and their runners are halted (agentdojo_runs.pause_endpoint)."""
    gone = code == "gone"
    try:
        with ctx.batches.cv:
            cur = ctx.batches.cur
            on_it = cur is not None and cur.status == "running" and endpoint_id in lambda_endpoint_ids(cur.spec)
            ids = [cur.id] if on_it else []
            if gone:  # a batch waiting behind another's GPU preparation (LAMBDA_QUEUE) counts as a queued one
                for r in _using(ctx, endpoint_id, "status IN ('queued', 'paused')"):
                    waits = r["status"] == "queued" or r["note"] in _LAMBDA_WAITING or r["note"] == LAMBDA_QUEUE
                    if waits and r["batch_id"] not in ids:
                        ids.append(r["batch_id"])
            for bid in ids:
                if _status(ctx, bid, ctx.store.batch(bid)["status"]) in ("queued", "running"):
                    ctx.batches.control(bid, "pause")
                ctx.store.update_batch(bid, note=LAMBDA_GONE if gone else LAMBDA_PAUSED)
            _release_queue(ctx)
    finally:
        _agentdojo_part(ctx, agentdojo_runs.pause_endpoint, endpoint_id,
                        agentdojo_runs.NOTE_LAMBDA_GONE if gone else agentdojo_runs.NOTE_LAMBDA)


def _lambda_failed(ctx, endpoint_id, reason):
    """on_failed: a launch step or a reconnect failed, or the boot stalled. The batches held for the endpoint get
    LAMBDA_PREP_FAILED and the reason, and wait for the user (다시 띄우기 resumes them, which retries); its AgentDojo
    jobs that waited for it get lambda_failed (F20), and wait for the user's 이어서 돌리기, which asks for it again."""
    try:
        with ctx.batches.cv:
            for r in _using(ctx, endpoint_id, "status='paused'"):
                if r["note"] in _LAMBDA_WAITING:
                    ctx.store.update_batch(r["batch_id"], note=LAMBDA_PREP_FAILED + (reason or "other"))
            _release_queue(ctx)
    finally:
        _agentdojo_part(ctx, agentdojo_runs.endpoint_failed, endpoint_id, reason)


def lambda_launched(ctx, endpoint_id):
    """POST /v1/lambda/servings launched the endpoint for a batch (purpose "batch": the GPU table of a batch whose GPU
    could not be prepared, or whose instance is gone). The batches waiting for the user on it (LAMBDA_PREP_FAILED,
    LAMBDA_GONE) are held again with LAMBDA_PREP, and their Lambda endpoints are demanded (the user's launch carries the
    batch on; the launched one answers that it is launching); on_ready carries them on. Called with no lock held."""
    def waits_for_user(note):
        return (note or "").startswith(LAMBDA_PREP_FAILED) or note == LAMBDA_GONE
    chosen = [r["batch_id"] for r in _using(ctx, endpoint_id, "status='paused'") if waits_for_user(r["note"])]
    held = []
    with ctx.batches.cv:
        for bid in chosen:
            b = ctx.store.batch(bid)
            if _status(ctx, bid, b["status"]) == "paused" and waits_for_user(b["note"]):
                ctx.store.update_batch(bid, note=LAMBDA_PREP)
                held.append((bid, lambda_endpoint_ids(b["spec"])))
    for bid, endpoint_ids in held:
        _demand(ctx, bid, endpoint_ids)


def _ran_on_an_ended_serving(ctx, spec):
    """At start, from the rows only: whether the batch ran on a serving of an endpoint that has no live serving left
    (F6's LAMBDA_GONE, R-P4-12)."""
    return any(_last_serving(spec, e) is not None and not _live_rows(ctx, e) for e in lambda_endpoint_ids(spec))


def start_workers(ctx):
    """Build and start the batch runner and the judge, the sandbox's monitor and the AgentDojo scheduler. Batches the
    app paused when it last quit carry on, and so do the queued ones; a "docker" one only once its sandbox is ready
    (with Docker off it stays paused). A batch the user paused stays paused, and so does one that waited for its sandbox
    (resuming prepares again). One with a Lambda endpoint that was running or held for its GPU server: LAMBDA_GONE when
    a serving it ran on has ended (F6), held for the reattach's on_ready when it ran on one still live, else back in
    the queue (R-P4-12); batches that waited behind a GPU preparation go back to the queue. The manager's uses and
    callbacks are set before its monitor starts, last. A second call does nothing."""
    if ctx.sandbox is not None:
        ctx.sandbox.start()  # its own thread: Docker is first looked at after the ready line, never on the boot path
    if ctx.agentdojo is not None:
        ctx.agentdojo.start()  # its own thread; AgentDojo jobs left running when the app quit are queued again
    with _START_LOCK:
        if ctx.batches is not None:
            return
        ctx.batches = AppBatchRunner(ctx.store, AppJobs(ctx))
        ctx.judges = judgelog.AppJudgeWorker(ctx.store, make_decide(ctx), app=ctx.app)
        ctx.store.recover_batches()
        for bid in _held(ctx):  # held when the app quit: what it waited on ended with that engine
            ctx.store.update_batch(bid, note=None)
        for r in ctx.store._all("SELECT batch_id FROM batches WHERE status='paused' AND note=?", (LAMBDA_QUEUE,)):
            ctx.store.update_batch(r["batch_id"], status="queued", note=None)  # back in the queue, in their order
        for r in ctx.store._all("SELECT batch_id FROM batches WHERE status='queued'", ()):
            if (ctx.store.batch(r["batch_id"])["spec"] or {}).get("sandbox") == "docker":
                # queued when the app quit: like a running one, it carries on below once its sandbox is ready (spec 8.6)
                ctx.store.update_batch(r["batch_id"], status="paused", note=RESTARTED)
        if ctx.sandbox is not None:  # once, here: each handler takes the runner's lock itself
            ctx.sandbox.on_ready(lambda: _sandbox_ready(ctx))
            ctx.sandbox.on_lost(lambda: _sandbox_lost(ctx))
            ctx.sandbox.on_prepare_end(lambda snap: _prepare_ended(ctx, snap))
            ctx.sandbox.on_failed(lambda reason: _executor_failed(ctx, reason))
        if ctx.lambda_mgr is not None:  # once, here, before its monitor starts; each handler takes the runner's lock
            ctx.lambda_mgr.uses = lambda endpoint_id: lambda_uses(ctx, endpoint_id)
            ctx.lambda_mgr.on_ready(lambda endpoint_id: _lambda_ready(ctx, endpoint_id))
            ctx.lambda_mgr.on_lost(lambda endpoint_id, code: _lambda_lost(ctx, endpoint_id, code))
            ctx.lambda_mgr.on_failed(lambda endpoint_id, reason: _lambda_failed(ctx, endpoint_id, reason))
        for b in ctx.store.batches(limit=100000):
            if b["status"] != "paused":
                continue
            spec, gpu = b["spec"], bool(lambda_endpoint_ids(b["spec"]))
            if gpu and (b["note"] == RESTARTED or b["note"] in _LAMBDA_WAITING) and _ran_on_an_ended_serving(ctx, spec):
                ctx.store.update_batch(b["batch_id"], note=LAMBDA_GONE)  # F6: the user resumes it
            elif b["note"] == RESTARTED or gpu and b["note"] in _LAMBDA_WAITING:
                # a batch that ran on a serving still live goes on on it (the reattach's on_ready); one that never had a
                # serving is queued and launches at its turn (R-P4-12)
                ran = gpu and any(_last_serving(spec, e) is not None for e in lambda_endpoint_ids(spec))
                try:
                    resume_batch(ctx, b["batch_id"], prepare_gpu=ran)  # a "docker" batch waits for its sandbox
                except SandboxOff:  # Docker is off: it stays paused; "이어서 돌리기" asks again
                    if b["note"] in _LAMBDA_WAITING:  # never a GPU hold that nothing moves: it would hold the queue
                        ctx.store.update_batch(b["batch_id"], note=RESTARTED)
        ctx.batches.start()
        ctx.judges.start()
        if ctx.lambda_mgr is not None:  # last: the batch runner and the judge are up, the callbacks set above
            ctx.lambda_mgr.start()
