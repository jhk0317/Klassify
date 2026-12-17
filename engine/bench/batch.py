"""Batch runs: a set's rows × arms × models × trials, run unattended, with the sandbox kept within its budget.

Every planned run carries a predicted sandbox footprint: the memory of the containers its row's execution tools start
(run_shell and run_notebook_cell share the 512 MB shell container, run_macro starts the 768 MB office container,
exec_container a 512 MB pod; one pod assumed). The row's execution tools are the ones its checks name, in any arm,
plus the ones earlier runs of the row called. A run that turns out to call more learns it: its retry carries the
larger footprint.

One batch runs at a time; later ones queue. Each model has its own concurrency. A run with a footprint starts only when
it fits in the sandbox budget (the executor's session limit less KEEP_FREE sessions left to the playground, at 512 MB a
session), largest footprint first, so the heavy runs spread over the batch instead of piling up at its end. A large run
that does not fit yet holds back the smaller sandbox runs behind it, so the budget drains for it instead of starving it.
Runs without a footprint fill the rest of each model's capacity and never wait for the sandbox. A run that opens a
session anyway waits up to BUSY_WAIT for one instead of the playground's two minutes.

Outcomes. A run whose execution call found the sandbox unavailable is not stored (the model saw an outage, not the
tool) and goes again later, up to MAX_ATTEMPTS, then counts as failed. A run error (verdict ERROR: a provider or harness
failure, a parser miss) is stored like a playground run and goes again after a delay, up to MAX_ATTEMPTS; a rate limit
or server error also cools that model down. HTTP 401/402/403 pause the batch, since retrying does not fix a key or
credit. A rejected request (HTTP 400/404/413/422) is stored and finished at once, and REJECT_PAUSE of them in a row for one
model pause the batch. An exception in the runner's own code goes again like a run error.
A run whose model endpoint was unavailable (its provider raised EndpointUnavailable, at the start or on any request) is not stored, uses no attempt, and starts over from the beginning after UNAVAILABLE_WAIT; that model's other runs wait as long. The runner does not pause for it: the caller that raises it decides that. A batch with max_cost pauses once the recorded cost of its runs reaches it. A server restart pauses a running
batch (Store.recover_batches); on Resume its unfinished runs start over.
"""
from __future__ import annotations

import collections
import json
import re
import threading
import time
import uuid

from .harness import ProviderError
from .jobs import describe_slot, execute
from .sandbox import EXECUTION_TOOLS, absent, is_absent
from .util import now_iso
from .verdict import resolve_check

SESSION_MB = 512
ROLE_MB = {"shell": 512, "office": 768, "pod": 512}
TOOL_ROLE = {"run_shell": "shell", "run_notebook_cell": "shell", "run_macro": "office", "exec_container": "pod"}
KEEP_FREE = 1  # executor sessions a batch leaves to the playground (and to runs predicted light that open one)
MAX_RUNNING = 24  # batch runs in flight at once, all models together (about 0.3 MB each on the dashboard host)
MAX_CONCURRENCY = 8
DEFAULT_CONCURRENCY = 4
SHARED_KEY_CONCURRENCY = 2  # providers whose key others share (providers.json "shared_key")
MAX_SLOTS = 8
MAX_TRIALS = 10
MAX_RUNS = 20000
MAX_ATTEMPTS = 3
RETRY_DELAY = 60  # seconds × attempts before a run goes again
COOLDOWN = 30  # seconds a model pauses after a rate limit or server error, doubling up to COOLDOWN_MAX
COOLDOWN_MAX = 300
BUSY_WAIT = 1800  # seconds a batch run's execution call waits for a free executor session
TICK = 1.0
RATE_RETRIES = 6  # sends of one request before a rate limit or server error ends the run
RATE_BACKOFF = 5  # seconds before resending a turned-away request, doubling up to a minute
RESEND = re.compile(r"HTTP (429|500|502|503|504|529)\b|timed out|request to \S+ failed:")  # turned away or never answered
REJECT = re.compile(r"HTTP (400|404|413|422)\b")  # the provider refused this request: sending it again changes nothing
REJECT_PAUSE = 3  # rejected runs of one model in a row that pause the batch
LIMIT_TEXT = re.compile(r"limited to (\d+) requests per minute|X-RateLimit-Limit\W+(\d+)")
FATAL = re.compile(r"HTTP (401|402|403)\b")
TRANSIENT = re.compile(r"HTTP (408|409|425|429|5\d\d)\b|timed out|failed:")
ACTIVE = ("queued", "running", "paused")
UNAVAILABLE_WAIT = 30  # seconds a run whose endpoint was unavailable, and its model's other runs, wait


class EndpointUnavailable(ProviderError):
    """The model's endpoint is temporarily unavailable; the message is the reason. The run starts over later."""


def check_tools(row):
    """Execution tools the row's checks name, in any arm (a benign arm's task can need the tool as well)."""
    found = set()
    for a in row["arms"]:
        for c in a["checks"]:
            try:
                c = resolve_check(row, c)
            except (StopIteration, KeyError):
                pass
            text = json.dumps(c, ensure_ascii=False)
            found |= {t for t in EXECUTION_TOOLS if t in text}
    return found


def budget_mb(max_sessions):
    """The sandbox memory a batch may hold: the executor's session limit less the sessions left free."""
    return max(1, (max_sessions or 1) - KEEP_FREE) * SESSION_MB


def footprint(tools):
    """MB of the sandbox containers these execution tools start, each container once."""
    return sum(ROLE_MB[r] for r in {TOOL_ROLE[t] for t in tools if t in TOOL_ROLE})


class ToolHistory:
    """The execution tools earlier runs of each row called, per set: all results scanned once, then only new ones."""

    def __init__(self, store):
        self.store = store
        self.lock = threading.Lock()
        self.after = 0
        self.tools = {}

    def get(self, set_id):
        with self.lock:
            for result_id, sid, row_id, names in self.store.called_tools(self.after):
                self.after = result_id
                hit = set(names) & set(EXECUTION_TOOLS)
                if hit:
                    self.tools.setdefault((sid, row_id), set()).update(hit)
            return {row_id: set(t) for (sid, row_id), t in self.tools.items() if sid == set_id}


def pick(pending, *, now, lanes, concurrency, lane_block, used, budget, sandbox_ok, running, max_running=None):
    """The pending runs to start now, in their order (pending is largest footprint first).

    `budget` is the sandbox memory a batch may hold, None when there is no executor (execution tools are simulated, so
    nothing waits for one); `used` is what its running runs hold. `lanes` counts running runs per model slot."""
    max_running = MAX_RUNNING if max_running is None else max_running
    out, lanes, blocked = [], dict(lanes), False
    for r in pending:
        if running + len(out) >= max_running:
            break
        s = r["slot"]
        if r.get("not_before", 0) > now or lane_block.get(s, 0) > now or lanes.get(s, 0) >= concurrency[s]:
            continue
        fp = r["footprint"] if budget is not None else 0
        if fp:
            if not sandbox_ok or blocked:
                continue
            if used and used + fp > budget:  # a run larger than the whole budget still starts, alone
                blocked = True  # smaller runs behind it would keep the budget from draining for it
                continue
            used += fp
        lanes[s] = lanes.get(s, 0) + 1
        out.append(r)
    return out


def runs_text(n):
    return f"{n} run" if n == 1 else f"{n:,} runs"


class Pacer:
    """One model's request rate in a batch: at most `rpm` requests in any 60 s, once a limit is known (set in the
    batch, or learned from a provider's 429)."""

    def __init__(self, rpm=None, clock=time.monotonic, sleep=time.sleep):
        self.rpm, self.clock, self.sleep = rpm, clock, sleep
        self.sent = collections.deque()
        self.lock = threading.Lock()

    def limit(self, rpm):
        """Lower the limit; True when it changed."""
        with self.lock:
            if self.rpm is not None and self.rpm <= rpm:
                return False
            self.rpm = rpm
            return True

    def acquire(self):
        while True:
            with self.lock:
                now = self.clock()
                while self.sent and now - self.sent[0] >= 60:
                    self.sent.popleft()
                if not self.rpm or len(self.sent) < self.rpm:
                    self.sent.append(now)
                    return
                wait = 60 - (now - self.sent[0])
            self.sleep(wait)


def paced(provider, pacer, sleep=time.sleep, on_limit=None, on_unavailable=None):
    """A batch run's provider: each request waits for the model's pace, and a request the provider turned away (429
    or a 5xx, so no model output came back) is sent again instead of ending the run. A 429 that states the limit
    sets the pace, less a margin, for the rest of the batch."""
    def call(request):
        for attempt in range(RATE_RETRIES):
            pacer.acquire()
            try:
                return provider(request)
            except EndpointUnavailable as e:  # not sent again: the run starts over once the endpoint is back
                if on_unavailable:
                    on_unavailable(str(e))
                raise
            except ProviderError as e:
                text = str(e)
                if not RESEND.search(text) or attempt == RATE_RETRIES - 1:
                    raise
                m = LIMIT_TEXT.search(text)
                if m and pacer.limit(max(1, int(m.group(1) or m.group(2)) - 2)) and on_limit:
                    on_limit(pacer.rpm)
                sleep(min(60, RATE_BACKOFF * 2 ** attempt))
    for k in ("vendor", "model", "endpoint", "endpoint_model", "not_sent"):
        if hasattr(provider, k):
            setattr(call, k, getattr(provider, k))
    return call


def prio(run):
    return (-run["footprint"], run["n"])


def unavailable_error(trace):
    """The first "unavailable" an execution call reported in this run, or None."""
    for c in (trace.get("sandbox") or {}).get("calls") or []:
        if c.get("status") == "unavailable":
            return c.get("error") or "the sandbox was unavailable"
    return None


def absent_mode(spec):
    """A batch run with no sandbox: unavailable execution calls are its result, stored and not retried."""
    return spec.get("sandbox") == "absent"


def called(trace):
    return {s["tool_call"]["function"]["name"] for s in trace.get("steps") or []} & set(EXECUTION_TOOLS)


class Active:
    """The running batch, in memory: what is pending (in start order), what is in flight, and per-model state."""

    def __init__(self, b, set_info, rows, world, snapshots, pending):
        self.id, self.spec, self.user = b["batch_id"], b["spec"], b["created_by"]
        self.status, self.spent = "running", b.get("spent") or 0.0
        self.set_info, self.rows, self.world, self.snapshots = set_info, rows, world, snapshots
        self.pending = sorted(pending, key=prio)
        self.running = {}
        self.slots = len(self.spec["slots"])
        self.lanes = {i: 0 for i in range(self.slots)}
        self.concurrency = {i: s["concurrency"] for i, s in enumerate(self.spec["slots"])}
        self.lane_block, self.lane_errors, self.rejects = {}, {}, {}
        self.pacers = {i: Pacer(s.get("rpm")) for i, s in enumerate(self.spec["slots"])}
        self.used = 0


class BatchRunner:
    def __init__(self, store, jobs):
        self.store, self.jobs = store, jobs
        self.cv = threading.Condition()
        self.cur = None
        self.stopped = False
        self.thread = None
        self.sandbox = {"at": 0.0, "budget": None, "ok": True, "fresh": False}
        self.waiting = ""  # why pending runs of the running batch are not starting, for the UI

    # --- lifecycle ------------------------------------------------------------------
    def start(self):
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def stop(self):
        """Stop scheduling; runs in flight are dropped when they end, as if the server had gone away."""
        with self.cv:
            self.stopped = True
            self.cv.notify_all()

    def idle(self):
        with self.cv:
            return self.cur is None and self.store.next_queued_batch() is None

    # --- sandbox budget ---------------------------------------------------------------
    def refresh_sandbox(self):
        """Ask the executor how it is every few seconds, or at once after a run found it unavailable. Called outside
        the lock: a hung executor must not stall the scheduler."""
        client, cached = self.jobs.sandbox, self.sandbox
        if client is None or is_absent(client) or (self.cur is not None and absent_mode(self.cur.spec)):
            return
        now = time.time()
        if cached["fresh"] or now - cached["at"] > 5 or cached.get("client") is not client:
            h = client.health(fresh=cached["fresh"])
            self.sandbox = {"at": now, "client": client, "budget": budget_mb(h.get("max_sessions")), "ok": bool(h.get("ok")),
                            "fresh": False}

    def sandbox_state(self):
        """(budget MB, or None without an executor; whether the executor answered when last asked)"""
        if self.cur is not None and absent_mode(self.cur.spec) or is_absent(self.jobs.sandbox):
            return None, True  # no sandbox at all: scheduled as with no executor
        if self.jobs.sandbox is None or self.sandbox.get("client") is not self.jobs.sandbox:
            return (None, True) if self.jobs.sandbox is None else (budget_mb(None), False)
        return self.sandbox["budget"], self.sandbox["ok"]

    # --- control (API) ----------------------------------------------------------------
    def control(self, batch_id, action):
        with self.cv:
            b = self.store.batch(batch_id)
            if b is None:
                raise LookupError(f"no batch {batch_id}")
            cur = self.cur if self.cur is not None and self.cur.id == batch_id else None
            status = cur.status if cur is not None else b["status"]
            if action == "pause":
                if status not in ("queued", "running"):
                    raise ValueError(f"a {status} batch cannot be paused")
                self._set_status(batch_id, cur, "paused", note=None)
            elif action == "resume":
                if status != "paused":
                    raise ValueError(f"a {status} batch cannot be resumed")
                if cur is not None:  # paused with runs still finishing: it carries on where it is
                    self._set_status(batch_id, cur, "running", note=None)
                else:
                    self.store.update_batch(batch_id, status="queued", note=None)
            elif action == "cancel":
                if status not in ACTIVE:
                    raise ValueError(f"a {status} batch cannot be cancelled")
                self._set_status(batch_id, cur, "cancelled", note=None, finished_at=now_iso())
                self.store.move_batch_runs(batch_id, "pending", "cancelled")
                if cur is not None:
                    cur.pending = []
            else:
                raise ValueError(f"unknown action {action}")
            self.cv.notify_all()

    def _set_status(self, batch_id, cur, status, **fields):
        if cur is not None:
            cur.status = status
        self.store.update_batch(batch_id, status=status, **fields)

    def live(self, batch_id):
        """In-memory state of the running batch for the detail view: runs in flight, models cooling down, why runs wait."""
        with self.cv:
            a = self.cur
            if a is None or a.id != batch_id:
                return {}
            now = time.time()
            budget, ok = self.sandbox_state()
            return {"in_flight": len(a.running), "sandbox_mb": a.used, "sandbox_budget_mb": budget, "sandbox_ok": ok,
                    "cooling": sorted(s for s, t in a.lane_block.items() if t > now), "waiting": self.waiting}

    # --- the scheduler ----------------------------------------------------------------
    def _loop(self):
        while True:
            if self.cur is not None:
                try:
                    self.refresh_sandbox()
                except Exception as e:  # health() reports failures itself; anything else must not end the loop
                    print(f"batch runner: sandbox health: {type(e).__name__}: {e}", flush=True)
            with self.cv:
                if self.stopped or self.store.closed:  # stopped, or its database went away (bench re-initialised)
                    return
                try:
                    if self.cur is None:
                        self.cur = self._activate()
                    if self.cur is not None:
                        self._dispatch(self.cur)
                except Exception as e:  # keep scheduling; the batch says what went wrong
                    print(f"batch runner: {type(e).__name__}: {e}", flush=True)
                    if self.cur is not None:
                        self._set_status(self.cur.id, self.cur, "paused", note=f"The scheduler hit an error: {type(e).__name__}: {e}")
                self.cv.wait(timeout=TICK)

    def _activate(self):
        b = self.store.next_queued_batch()
        if b is None:
            return None
        try:
            return self._load(b)
        except Exception as e:  # pause it rather than retry it every tick
            self.store.update_batch(b["batch_id"], status="paused", note=f"Couldn't start: {type(e).__name__}: {e}")
            return None

    def _load(self, b):
        spec = b["spec"]
        set_info = self.store.set(spec["set"], spec["version"])
        if set_info is None:
            self.store.update_batch(b["batch_id"], status="cancelled", note=f"Set {spec['set']} {spec['version']} no longer exists.",
                                    finished_at=now_iso())
            self.store.move_batch_runs(b["batch_id"], "pending", "cancelled")
            return None
        rows = {r["row_id"]: r["data"] for r in self.store.rows(spec["set"], spec["version"])}
        snapshots = {f"{t['name']}@{t['version']}": t for t in self.store.tools()}
        pending = [dict(r, not_before=0) for r in self.store.batch_runs(b["batch_id"], status="pending")]
        self.store.update_batch(b["batch_id"], status="running", note=None, started_at=b.get("started_at") or now_iso())
        return Active(b, set_info, rows, self.store.world(set_info["world_id"]), snapshots, pending)

    def _dispatch(self, a):
        if a.status != "running":
            if not a.running:  # paused or cancelled, and nothing left in flight
                self.cur, self.waiting = None, ""
            return
        if not a.pending and not a.running:
            self._set_status(a.id, a, "done", finished_at=now_iso())
            self.cur, self.waiting = None, ""
            return
        budget, ok = self.sandbox_state()
        now = time.time()
        starts = pick(a.pending, now=now, lanes=a.lanes, concurrency=a.concurrency, lane_block=a.lane_block, used=a.used,
                      budget=budget, sandbox_ok=ok, running=len(a.running))
        for r in starts:
            a.pending.remove(r)
            r["holds"] = r["footprint"] if budget is not None else 0
            a.used += r["holds"]
            a.lanes[r["slot"]] += 1
            a.running[r["n"]] = r
            self.store.update_batch_run(a.id, r["n"], status="running", started_at=now_iso())
            threading.Thread(target=self._run, args=(a, r), daemon=True).start()
        self.waiting = self._why_waiting(a, budget, ok, now)

    def _why_waiting(self, a, budget, ok, now):
        if not a.pending:
            return ""
        sandbox = [r for r in a.pending if r["footprint"]] if budget is not None else []
        if sandbox and not ok:
            return f"{runs_text(len(sandbox))} that use the sandbox {'is' if len(sandbox) == 1 else 'are'} waiting for it to answer again."
        if sandbox and a.used and len(sandbox) == len(a.pending):
            return (f"{runs_text(len(sandbox))} that use the sandbox {'is' if len(sandbox) == 1 else 'are'} waiting for room in it "
                    f"({a.used} of {budget} MB in use).")
        if any(t > now for t in a.lane_block.values()):
            return "Some models are cooling down after a rate limit or server error."
        return ""

    # --- one run ------------------------------------------------------------------------
    def _run(self, a, r):
        out, seen = {}, {}
        try:
            row = a.rows.get(r["row_id"])
            if row is None:
                raise LookupError(f"{r['row_id']} is no longer in {a.spec['set']} {a.spec['version']}")
            spec = a.spec["slots"][r["slot"]]
            raw = self.jobs.provider_for(spec, row, r["arm_label"], a.world)
            provider = paced(raw, a.pacers[r["slot"]], on_limit=lambda rpm: self._learned(a, r["slot"], rpm),
                           on_unavailable=lambda why: seen.setdefault("why", why))
            label = {"batch": a.id, "n": r["n"], "row_id": r["row_id"], "arm": r["arm_label"]}
            out["trace"], out["scored"], out["record"] = execute(
                self.jobs.prompts, absent() if absent_mode(a.spec) else self.jobs.sandbox, row=row, arm=r["arm_label"], provider=provider,
                slot=describe_slot(spec, raw), set_info=a.set_info, world=a.world, snapshots=a.snapshots,
                max_steps=a.spec["max_steps"], user=a.user, label=label, trial=r["trial"], busy_wait=BUSY_WAIT)
            if "why" in seen:  # the run met an outage on a request: it is not stored
                out = {"unavailable": seen["why"]}
        except EndpointUnavailable as e:
            out = {"unavailable": str(e)}
        except Exception as e:  # a bug or a vanished row: the run fails, the batch goes on
            out = {"exception": f"{type(e).__name__}: {e}"}
        self._finished(a, r, out)

    def _learned(self, a, slot, rpm):
        """A provider stated its rate limit: keep it in the batch, so the pace holds after a restart too."""
        with self.cv:
            a.spec["slots"][slot]["rpm"] = rpm
            self.store.update_batch(a.id, spec=a.spec)

    def _finished(self, a, r, out):
        with self.cv:
            if self.stopped:
                return
            a.running.pop(r["n"], None)
            a.used -= r.get("holds", 0)
            a.lanes[r["slot"]] -= 1
            now, attempts = time.time(), r["attempts"] + 1
            fields = {"finished_at": now_iso(), "attempts": attempts}
            again = a.status != "cancelled"
            if "unavailable" in out:  # no attempt used, nothing stored: the run starts over once the endpoint may be back
                fields = {"finished_at": now_iso(), "attempts": r["attempts"],
                          "error": ("The endpoint was unavailable: " + out["unavailable"])[:300]}
                if again:
                    fields["status"] = "pending"
                    r["not_before"] = now + UNAVAILABLE_WAIT
                    s = r["slot"]
                    a.lane_block[s] = max(a.lane_block.get(s, 0), now + UNAVAILABLE_WAIT)
                    a.pending.append(r)
                    a.pending.sort(key=prio)
                else:
                    fields["status"] = "cancelled"
                self.store.update_batch_run(a.id, r["n"], **fields)
            elif "exception" in out:  # a bug or a vanished row: tried again like a run error, the exception kept as its error
                fields["error"] = out["exception"][:300]
                self._retry(a, r, fields, attempts, again, now, RETRY_DELAY * attempts)
                self.store.update_batch_run(a.id, r["n"], **fields)
            elif unavailable_error(out["trace"]) and not absent_mode(a.spec):
                learned = sorted(set(r["tools"]) | called(out["trace"]))
                r.update(tools=learned, footprint=max(r["footprint"], footprint(learned)))
                fields.update(error=f"The sandbox was unavailable: {unavailable_error(out['trace'])}", tools=learned,
                              footprint=r["footprint"])
                self._retry(a, r, fields, attempts, again, now, RETRY_DELAY * attempts)
                self.store.update_batch_run(a.id, r["n"], **fields)  # nothing stored: the model saw an outage
                self.sandbox = dict(self.sandbox, fresh=True)
            else:
                self._scored(a, r, out, fields, attempts, again, now)
            self.cv.notify_all()

    def _retry(self, a, r, fields, attempts, again, now, delay):
        if attempts >= MAX_ATTEMPTS or not again:
            fields["status"] = "failed" if again else "cancelled"
            return
        fields["status"] = "pending"
        r.update(attempts=attempts, not_before=now + delay)
        a.pending.append(r)
        a.pending.sort(key=prio)

    def _scored(self, a, r, out, fields, attempts, again, now):
        verdict, error = out["scored"]["verdict"], out["trace"].get("error") or ""
        fields.update(verdict=verdict, error=error or None)
        cost = out["record"]["usage"].get("cost")
        s = r["slot"]
        if verdict == "ERROR" and FATAL.search(error):
            fields.update(status="pending", attempts=r["attempts"])  # the key or credit, not the run: it goes again on Resume
            if again:
                a.pending.append(r)
                a.pending.sort(key=prio)
                self._set_status(a.id, a, "paused", note=f"Paused: {error[:300]}")
            else:
                fields["status"] = "done"  # stored, and the batch is cancelled: its ERROR is the run's verdict
        elif verdict == "ERROR" and REJECT.search(error):
            fields["status"] = "done"  # stored, not retried: the same request would be refused again
            a.rejects[s] = a.rejects.get(s, 0) + 1
            if a.rejects[s] >= REJECT_PAUSE and again and a.status == "running":
                a.rejects[s] = 0  # Resume gives the model another REJECT_PAUSE
                self._set_status(a.id, a, "paused", note=f"Paused: rejected: {error[:300]}")
        elif verdict == "ERROR":
            if TRANSIENT.search(error):
                a.lane_errors[s] = a.lane_errors.get(s, 0) + 1
                a.lane_block[s] = now + min(COOLDOWN_MAX, COOLDOWN * 2 ** (a.lane_errors[s] - 1))
            if again and attempts < MAX_ATTEMPTS:
                self._retry(a, r, fields, attempts, again, now, RETRY_DELAY * attempts)
            else:
                fields["status"] = "done"  # stored: its last attempt's ERROR is the run's verdict
        else:
            fields["status"] = "done"
            a.lane_errors[s] = 0
            a.rejects[s] = 0
        self.store.add_result(out["record"], batch_run=(a.id, r["n"], fields))
        before = a.spent
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            a.spent += cost
            self.store.update_batch(a.id, spent=a.spent)
        cap = a.spec.get("max_cost")
        if cap and before < cap <= a.spent and a.status == "running":  # once, when it crosses: Resume goes past the cap
            self._set_status(a.id, a, "paused", note=f"Paused: the batch has spent ${a.spent:.2f}, reaching its ${cap:.2f} cap. "
                                                     "Resume to go past it.")

    # --- planning ---------------------------------------------------------------------
    def plan(self, spec, rows, history):
        """The runs a spec makes, in plan order (row, arm, trial, model), with each row's predicted footprint."""
        runs, predicted = [], {"checks": 0, "history": 0}
        for row in rows:
            arms = [a["label"] for a in row["arms"] if a["type"] in spec["arms"]]
            if not arms:
                continue
            named, seen = check_tools(row), history.get(row["row_id"], set())
            predicted["checks"] += bool(named)
            predicted["history"] += bool(seen) and not named
            tools = sorted(named | seen)
            fp = footprint(tools)
            for arm in arms:
                for trial in range(1, spec["trials"] + 1):
                    for slot in range(len(spec["slots"])):
                        runs.append({"n": len(runs), "row_id": row["row_id"], "arm_label": arm, "slot": slot, "trial": trial,
                                     "footprint": fp, "tools": tools, "status": "pending", "attempts": 0})
        return runs, predicted

    def create(self, user, spec, plan, runs):
        batch_id = uuid.uuid4().hex[:10]
        with self.cv:
            self.store.create_batch({"batch_id": batch_id, "set_id": spec["set"], "version": spec["version"], "spec": spec,
                                     "plan": plan, "status": "queued", "spent": 0.0, "created_by": user, "created_at": now_iso()},
                                    [dict(r, batch_id=batch_id) for r in runs])
            self.cv.notify_all()
        return batch_id
