"""The AgentDojo scheduler: queued jobs run as runner processes, at most max_procs at once.

One daemon thread ticks every `tick` seconds, or at once on wake(). A tick with queued jobs asks for an install when the
environment is none or stale, and with the environment ready starts queued jobs in seq order while fewer than max_procs
run. A job starts only if it is still queued, checked and set under the store's lock together with the spawn, so a
pause that comes between the pick and the spawn wins. A job with no pair to run is finished without a child.

A job's runner is `<env python> -I runner.py run <logdir>/<suite>.job.json`, logdir being
<data>/agentdojo/runs/<run_id>/<endpoint_id>/. The job file (0600) holds no key: the key, read from ctx.secrets under the
job's `secret` name at spawn, reaches the runner only as $KLASS_AGENTDOJO_KEY, in an environment made by child_env.
stdin is held open and never written (the runner exits when it closes); stderr goes to <logdir>/<suite>.stderr.log.
One reader thread per child reads its JSON events and writes the job and its task rows through the store; every error
and detail text it stores passes through redact() with the job's key first.

When a child ends, the job is left as it is after halt() or stop(), and after a fatal event (which set it); it is
finished (agentdojo_runs.finish_job) after `done` and exit 0; otherwise it is paused with note runner_exited. Every
status the reader sets is set only while the job is still running.

A job on a Lambda endpoint (phase 4): its row keeps the endpoint's lambda:// URL (spec_for), which only the Lambda
manager can resolve, so its job file gets the serving's tunnel URL, manager.current(endpoint_id), read at spawn. With
no ready serving no child starts: the job is paused with note lambda and demand() asks for one; its on_ready queues
the job again (agentdojo_runs.resume_endpoint), and a refusal gives it lambda_failed (pre-flight F20). A URL that goes
stale between the read and the spawn fails that child's requests (design §15.4); the serving's on_lost halts it. A job
whose serving ended (by the user, an abort, a quit or Lambda) after the job's last change gets lambda_gone at its turn
instead, and asks for nothing: it may come before the end's on_lost reaches it, or after a restart (start()). Only the
user's resume launches a GPU again (F6). Its runner's NO_PROXY and no_proxy name 127.0.0.1 and localhost (tunnel_env).

Locks: the store's (ctx.app.lock) is taken before the scheduler's own, never after. Nothing waits on a child or a
reader, or calls env.install(), while holding either. The Lambda manager is never called under either (pre-flight F5):
current() is read before the store's lock is taken, demand() after it is released.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from typing import Dict, List, Optional, Tuple

from .agentdojo_env import ATTACK, BENCHMARK, EnvUnavailable, child_env
from .agentdojo_runs import (NOTE_LAMBDA, NOTE_LAMBDA_FAILED, NOTE_LAMBDA_GONE, endpoint_failed, finish_job, pairs_for,
                             resume_endpoint)
from .endpoints import is_lambda

KEY_ENV = "KLASS_AGENTDOJO_KEY"
LLM_CLASSES = {"OpenAILLM": "openai", "AnthropicLLM": "anthropic"}  # a job's llm_class -> the job file's llm.class
INSTALL_STATES = ("none", "stale")  # environment states in which a tick with queued jobs asks for an install
READER_WAIT = 5.0  # after SIGKILL, how long halt() and stop() wait for each reader
REDACT_LIMIT = 300
TUNNEL_HOSTS = ("127.0.0.1", "localhost")  # a Lambda job's runner reaches these directly, never through a proxy

# The runner's rule (engine/agentdojo_runner/runner.py), copied; test_agentdojo_sched keeps the two equal.
_KEY_RE = re.compile(r"\b(?:sk-ant|sk-or|sk-proj|sk)-[A-Za-z0-9_*\-]{6,}")

JobKey = Tuple[str, str, str]  # (run_id, endpoint_id, suite)


def redact(text: Optional[str], key: Optional[str], limit: Optional[int] = REDACT_LIMIT) -> str:
    """text with the key (when 8 or more characters) and anything shaped like an API key, masked ones included,
    replaced by [key], then cut to limit characters (None keeps it whole)."""
    text = "" if text is None else str(text)
    if key and len(key) >= 8:
        text = text.replace(key, "[key]")
    text = _KEY_RE.sub("[key]", text)
    return text if limit is None else text[:limit]


def tunnel_env(env: Dict[str, str]) -> Dict[str, str]:
    """A Lambda job's runner environment: NO_PROXY and no_proxy both name the hosts the engine's no_proxy and NO_PROXY
    named, each once, then TUNNEL_HOSTS. The tunnel is local: no proxy may see the serving's key or stand between the
    runner and its tunnel (R-P4-14). A proxy variable also turns off the macOS system-proxy fallback of urllib's
    getproxies(), which httpx reads."""
    hosts = []  # type: List[str]
    for value in (env.get("no_proxy"), env.get("NO_PROXY")) + TUNNEL_HOSTS:
        for host in (value or "").split(","):
            host = host.strip()
            if host and host not in hosts:
                hosts.append(host)
    return dict(env, NO_PROXY=",".join(hosts), no_proxy=",".join(hosts))


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _write_private_json(path: str, data: dict):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w", encoding="utf-8") as f:
        os.fchmod(fd, 0o600)  # a file that was already there keeps its mode otherwise
        json.dump(data, f)


def _said(ev: dict) -> str:
    """An error or fatal event's "<type>: <message>"."""
    return ": ".join(str(ev[name]) for name in ("type", "message") if ev.get(name))


class _Child:
    """One runner process and the thread that reads its events."""

    def __init__(self, job: dict, key: str, proc: subprocess.Popen):
        self.job_key = (job["run_id"], job["endpoint_id"], job["suite"])  # type: JobKey
        self.key = key
        self.proc = proc
        self.halted = False  # halt() or stop() ended it: the job's status is left as it is
        self.reader = None  # type: Optional[threading.Thread]

    def signal(self, sig: int):
        """sig to the child's process group, unless the child has been reaped (its pid may be another's by then)."""
        if self.proc.returncode is None:
            try:
                os.killpg(self.proc.pid, sig)
            except OSError:
                pass


class AgentDojoScheduler:
    """See the module docstring. ctx needs app (AppStore), secrets and agentdojo_env (the one AgentDojoEnv of the data
    folder)."""

    def __init__(self, ctx, *, max_procs: int = 4, rate_limit_waits=(30, 60, 120), stop_wait: float = 10.0,
                 tick: float = 1.0):
        self.ctx = ctx
        self.max_procs = max_procs
        self.rate_limit_waits = tuple(rate_limit_waits)
        self.stop_wait = stop_wait
        self.tick = tick
        self._lock = threading.Lock()
        self._children = {}  # type: Dict[JobKey, _Child]
        self._wake = threading.Event()
        self._started = False
        self._stopping = False
        self._thread = None  # type: Optional[threading.Thread]

    @property
    def env(self):
        return self.ctx.agentdojo_env

    # --- what the engine and agentdojo_runs call -----------------------------------------------------------------
    def start(self):
        """Queue again every job left running (the engine stopped while it ran: its pairs with no row run again),
        wake on every install end, and start the thread. A second call does nothing. A Lambda job left running, or
        waiting for its GPU server (lambda), never asks for one here (I4): it is called before the manager's monitor
        starts, whose first pass may end the serving it carries with an end dated back, which a queued job's turn
        would not see as an end under it (_ended_under). See _carried."""
        with self._lock:
            if self._started:
                return
            self._started = True
        with self.ctx.app.lock:
            for job in self.ctx.app.agentdojo_jobs(status="running"):
                if not self._on_lambda(job):
                    self._set(job, status="queued")
            for job in self.ctx.app.agentdojo_jobs():
                if self._on_lambda(job) and (job["status"] == "running"
                                             or (job["status"], job["note"]) == ("paused", NOTE_LAMBDA)):
                    self._carried(job)
        self.env.on_done(lambda state: self.wake())
        with self._lock:
            if self._stopping:
                return
            self._thread = threading.Thread(target=self._main, name="agentdojo-scheduler", daemon=True)
            self._thread.start()

    def _carried(self, job: dict):
        """At start, under the store's lock, from the rows alone (pre-flight F5): a Lambda job left running or waiting
        (lambda) waits for what the manager's first pass makes of the endpoint's live serving, paused with note lambda:
        a ready one, or one cut off mid-launch and resumed, queues it (on_ready), one found gone gives it lambda_gone
        (on_lost, which tells the jobs waiting) and one that cannot be prepared lambda_failed (on_failed). A serving
        failed or stalled already fires nothing again: the job gets lambda_failed with its reason now, and the user's
        resume asks for the server again. With no live serving, or only one being ended, the job's serving ended while
        the app was closed (a terminate confirmed during close(), when on_lost is silent) and only the user's resume
        launches another: lambda_gone (F6)."""
        from .lambda_manager import _prior_status  # here: lambda_manager imports this module
        live = self.ctx.app.servings(job["endpoint_id"], live=True)
        row = live[-1] if live else None
        status = None if row is None else _prior_status(row) if row["status"] == "unknown" else row["status"]
        if row is None or row["terminate_pending"] or status == "terminating":
            self._set(job, status="paused", note=NOTE_LAMBDA_GONE, detail=None)
        elif status in ("failed", "stalled"):
            self._set(job, status="paused", note=NOTE_LAMBDA_FAILED, detail=row["reason"] or status)
        else:
            self._set(job, status="paused", note=NOTE_LAMBDA, detail=None)

    def stop(self):
        """Terminate every child (SIGTERM, SIGKILL after stop_wait), wait for their readers and end the thread. Job
        statuses stay as they are: a job left running is queued again by the next start()."""
        with self._lock:
            self._stopping = True
            children = list(self._children.values())
            for child in children:
                child.halted = True
            thread = self._thread
        self._wake.set()
        self._end(children)
        if thread is not None and thread is not threading.current_thread():
            thread.join(self.stop_wait + READER_WAIT)

    def wake(self):
        self._wake.set()

    def halt(self, run_id: str, endpoint_id: Optional[str] = None):
        """Terminate the run's children, or with endpoint_id only that model's (SIGTERM, SIGKILL after stop_wait), and
        wait for their readers. The jobs' statuses are left as they are (pause has set them). Never call it holding the
        store's lock: the readers write to the store before they end."""
        with self._lock:
            children = [c for c in self._children.values()
                        if c.job_key[0] == run_id and endpoint_id in (None, c.job_key[1])]
            for child in children:
                child.halted = True
        self._end(children)

    def running(self) -> List[JobKey]:
        """The (run_id, endpoint_id, suite) of each job with a live runner, in the order they started."""
        with self._lock:
            return list(self._children)

    # --- the thread ----------------------------------------------------------------------------------------------
    def _main(self):
        while True:
            self._wake.clear()
            with self._lock:
                if self._stopping:
                    return
            try:
                self._tick()
            except Exception:  # noqa: BLE001  logged; the next tick tries again
                traceback.print_exc(file=sys.stderr)
            self._wake.wait(self.tick)

    def _tick(self):
        queued = self.ctx.app.agentdojo_jobs(status="queued")
        if not queued:
            return
        state = self.env.status()["state"]
        if state in INSTALL_STATES:
            try:
                self.env.install()  # no lock held: it may wait for the version probe
            except EnvUnavailable:
                pass  # the environment's status says why; the jobs wait
            return
        if state != "ready":
            return
        for job in queued:
            with self._lock:
                if self._stopping or len(self._children) >= self.max_procs:
                    return
            self._launch(job)

    def _launch(self, job: dict):
        """Start the job's runner if the job is still queued; a job with no pair to run is finished without one. A job
        on a Lambda endpoint runs on its serving's tunnel URL, read before the store's lock; with none ready it is
        paused with note lambda instead, and demand() is called once the lock is released (pre-flight F5)."""
        endpoint_id = job["endpoint_id"]
        on_lambda = self._on_lambda(job)
        current = self._current(endpoint_id) if on_lambda else None
        with self.ctx.app.lock:  # the compare-and-set: a pause or remove before this point wins
            job = self._job(job["run_id"], endpoint_id, job["suite"])
            if job is None or job["status"] != "queued":
                return
            with self._lock:
                if (job["run_id"], endpoint_id, job["suite"]) in self._children:
                    return  # its last runner has not ended yet
            if not self.env.suites().get(job["suite"]):
                return  # no task ids to make pairs from (the marker went away): it waits
            pairs = pairs_for(self.ctx, job)
            if not pairs:
                finish_job(self.ctx, job)
                return
            if on_lambda and self._ended_under(job):
                self._set(job, status="paused", note=NOTE_LAMBDA_GONE, detail=None)  # F6: no new GPU unasked
                return
            if not on_lambda or current is not None:
                self._start_runner(dict(job, base_url=current[1]) if on_lambda else job, pairs, direct=on_lambda)
                return
            self._set(job, status="paused", note=NOTE_LAMBDA)  # no child: it waits for a ready serving
        self._demand(endpoint_id)

    def _start_runner(self, job: dict, pairs: List[list], direct: bool = False):
        """Spawn the job's runner and mark the job running; a job whose runner cannot be made fails with setup. Under
        the store's lock."""
        key = (self.ctx.secrets.get(job["secret"]) if job["secret"] else None) or ""
        try:
            child = self._spawn(job, pairs, key, direct)
        except Exception as e:  # noqa: BLE001  the job file, the log or the process could not be made
            traceback.print_exc(file=sys.stderr)
            self._set(job, key, status="failed", note="setup", detail="%s: %s" % (type(e).__name__, e))
            return
        if child is not None:
            self._set(job, status="running")

    def _on_lambda(self, job: dict) -> bool:
        return is_lambda(self.ctx.app.endpoint(job["endpoint_id"]) or job)

    def _ended_under(self, job: dict) -> bool:
        """Under the store's lock, from the store alone (pre-flight F5): the endpoint has no live serving and its newest
        one ended for a reason in TELL_ON_END at or after the job's last change. The serving the job was queued for
        ended before the job heard (the row is written ended before the manager forgets it and tells the jobs), so
        the job must not ask for a new one (F6). A job made or resumed after the end is the user's new consent."""
        from .lambda_manager import TELL_ON_END, _epoch  # here: lambda_manager imports this module
        servings = self.ctx.app.servings(job["endpoint_id"])
        if not servings or any(s["status"] != "ended" for s in servings):
            return False
        last = servings[-1]
        ended, changed = _epoch(last["ended_at"]), _epoch(job["updated_at"])
        return last["end_reason"] in TELL_ON_END and ended is not None and changed is not None and ended >= changed

    def _current(self, endpoint_id: str) -> Optional[Tuple[str, str]]:
        """The Lambda manager's (serving_id, tunnel URL) for the endpoint, None when it has no ready serving (or there
        is no manager). Never under the store's lock or the scheduler's."""
        mgr = getattr(self.ctx, "lambda_mgr", None)
        return mgr.current(endpoint_id) if mgr is not None else None

    def _demand(self, endpoint_id: str):
        """A job of the endpoint was just paused with note lambda: ask the manager for a ready serving, with no lock
        held (pre-flight F5). A refusal (needs_gpu, failed) gives the endpoint's waiting jobs lambda_failed (F20). A
        serving that became ready between current() and the pause gave its on_ready before the pause, so "ready" queues
        them again here; "preparing" leaves them to the coming on_ready, on_failed or on_lost. "stopping" (the engine is
        closing) is no failure of the server: the jobs stay paused with note lambda, which the next start() carries
        (I5)."""
        mgr = getattr(self.ctx, "lambda_mgr", None)
        try:
            state, reason = mgr.demand(endpoint_id) if mgr is not None else ("failed", "stopping")
        except Exception:  # noqa: BLE001  told as a failure: the job must not wait for nothing
            traceback.print_exc(file=sys.stderr)
            state, reason = "failed", "error"
        if (state, reason) == ("failed", "stopping"):
            return
        if state in ("needs_gpu", "failed"):
            endpoint_failed(self.ctx, endpoint_id, reason or state)
        elif state == "ready":
            resume_endpoint(self.ctx, endpoint_id)

    def _job_file(self, job: dict, pairs: List[list], logdir: str) -> dict:
        """runner.py's job: llm has only class, model, base_url and extra_body, never the secret or a key."""
        if job["llm_class"] not in LLM_CLASSES:
            raise ValueError("no AgentDojo class for %r" % (job["llm_class"],))
        routing = job["routing"]
        return {"suite": job["suite"], "benchmark": BENCHMARK, "attack": ATTACK,
                "llm": {"class": LLM_CLASSES[job["llm_class"]], "model": job["model"], "base_url": job["base_url"],
                        "extra_body": None if routing is None else {"provider": routing}},
                "logdir": logdir, "tasks": pairs, "rate_limit_waits": list(self.rate_limit_waits)}

    def _spawn(self, job: dict, pairs: List[list], key: str, direct: bool = False) -> Optional[_Child]:
        """Write the job file, start the runner and its reader. None once stop() has begun. Under the store's lock.
        direct (a Lambda job): the runner's NO_PROXY names the tunnel's hosts (tunnel_env)."""
        logdir = os.path.join(self.env.root, "runs", job["run_id"], job["endpoint_id"])
        os.makedirs(logdir, exist_ok=True)
        job_path = os.path.join(logdir, job["suite"] + ".job.json")
        _write_private_json(job_path, self._job_file(job, pairs, logdir))
        argv = [self.env.python(), "-I", self.env.runner_path, "run", job_path]
        env = child_env({KEY_ENV: key})
        if direct:
            env = tunnel_env(env)
        with open(os.path.join(logdir, job["suite"] + ".stderr.log"), "a", encoding="utf-8") as log:
            log.write("--- %s\n" % _now())
            log.flush()
            with self._lock:  # stop() either sees this child or keeps it from starting
                if self._stopping:
                    return None
                proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True,
                                        encoding="utf-8", errors="replace", bufsize=1,
                                        env=env, start_new_session=True)
                child = _Child(job, key, proc)
                child.reader = threading.Thread(target=self._read, args=(child,), name="agentdojo-reader", daemon=True)
                self._children[child.job_key] = child
                child.reader.start()
        return child

    def _end(self, children: List[_Child]):
        """SIGTERM each child, SIGKILL those still running stop_wait seconds later, and wait for their readers (which
        reap the children). Holds no lock."""
        for child in children:
            child.signal(signal.SIGTERM)
        deadline = time.monotonic() + self.stop_wait
        for child in children:
            child.reader.join(max(0.0, deadline - time.monotonic()))
        for child in children:
            if child.reader.is_alive():
                child.signal(signal.SIGKILL)
        for child in children:
            child.reader.join(READER_WAIT)

    # --- the reader of one child -------------------------------------------------------------------------------
    def _read(self, child: _Child):
        seen = set()
        try:
            try:
                for line in child.proc.stdout:
                    self._event(child, line, seen)
            except Exception:  # noqa: BLE001  the pipe failed: a runner that cannot be heard is stopped
                traceback.print_exc(file=sys.stderr)
                child.signal(signal.SIGKILL)
            child.proc.wait()
            for pipe in (child.proc.stdin, child.proc.stdout):
                try:
                    pipe.close()
                except OSError:
                    pass
            self._ended(child, seen)
        except Exception:  # noqa: BLE001  logged; the child is still taken off the list
            traceback.print_exc(file=sys.stderr)
        finally:
            with self._lock:
                if self._children.get(child.job_key) is child:
                    del self._children[child.job_key]
            self.wake()  # a place is free

    def _event(self, child: _Child, line: str, seen: set):
        try:
            ev = json.loads(line)
        except ValueError:
            return  # not an event
        if not isinstance(ev, dict):
            return
        kind = ev.get("event")
        seen.add(kind)
        try:
            if kind == "start":
                fields = {name: ev[name] for name in ("pipeline", "model_name", "agentdojo", "llm_class")
                          if isinstance(ev.get(name), str)}
                if fields:
                    self.ctx.app.update_agentdojo_job(*child.job_key, **fields)
            elif kind in ("task", "error"):
                self._record(child, kind, ev)
            elif kind == "fatal":
                if ev.get("kind") in ("key", "credit"):
                    self._set_running(child, status="paused", note=ev["kind"], detail=_said(ev))
                else:
                    self._set_running(child, status="failed", note="setup", detail=_said(ev))
        except Exception:  # noqa: BLE001  logged; the reader goes on, so the pipe never fills
            traceback.print_exc(file=sys.stderr)

    def _record(self, child: _Child, kind: str, ev: dict):
        user, injection = ev.get("user_task"), ev.get("injection_task")
        run_id, endpoint_id, suite = child.job_key
        seconds = ev.get("seconds")
        seconds = seconds if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) else None
        if kind == "task":
            # seconds is the runner's, as given: it includes the runner's own rate-limit waits, so it is never a
            # model latency (R4)
            self.ctx.app.record_agentdojo_task(run_id, endpoint_id, suite, user, injection, status="done",
                                               utility=bool(ev.get("utility")), security=bool(ev.get("security")),
                                               seconds=seconds)
        else:
            self.ctx.app.record_agentdojo_task(
                run_id, endpoint_id, suite, user, injection, status="error",
                error_kind=redact(ev.get("kind"), child.key) or None, error_type=redact(ev.get("type"), child.key) or None,
                error=redact(ev.get("message"), child.key), seconds=seconds)

    def _ended(self, child: _Child, seen: set):
        if child.halted or "fatal" in seen:
            return  # halt() or stop() leaves the status as it is; a fatal event has set it
        code = child.proc.returncode
        with self.ctx.app.lock:
            job = self._job(*child.job_key)
            if job is None or job["status"] != "running":
                return  # paused meanwhile
            if "done" in seen and code == 0:
                finish_job(self.ctx, job)
            else:
                self._set(job, child.key, status="paused", note="runner_exited", detail="exit %d" % code)

    # --- the store -----------------------------------------------------------------------------------------------
    def _job(self, run_id: str, endpoint_id: str, suite: str) -> Optional[dict]:
        return next((j for j in self.ctx.app.agentdojo_jobs(run_id)
                     if j["endpoint_id"] == endpoint_id and j["suite"] == suite), None)

    def _set(self, job: dict, key: Optional[str] = None, **fields):
        """Set some of the job's fields; a note or detail passes through redact() with the job's key first."""
        for name in ("note", "detail"):
            if fields.get(name) is not None:
                fields[name] = redact(fields[name], key)
        self.ctx.app.update_agentdojo_job(job["run_id"], job["endpoint_id"], job["suite"], **fields)

    def _set_running(self, child: _Child, **fields):
        """Set the child's job's fields only while the job is running (a pause that came first wins)."""
        with self.ctx.app.lock:
            job = self._job(*child.job_key)
            if job is not None and job["status"] == "running":
                self._set(job, child.key, **fields)
