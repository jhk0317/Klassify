"""The Lambda manager: it launches a serving of a Lambda endpoint in seven steps, retries a failed step, watches a serving
while it lives, ends it on request, when it is idle, at quit or at sleep, and gives each endpoint's tunnel URL while its
serving is ready.

A serving is one instance's life. launch() reserves the endpoint, writes the serving row and starts one worker thread for
the steps:
  1 launch    register the app's ssh key, make a host key, launch the instance with only the public half kept
  2 boot      poll the instance until it is active (BOOT_LIMIT from the step's start: then the serving is stalled)
  3 ssh       pin the host key in known_hosts, upload the helper, read the GPU and driver, open the tunnel
  4 prepare   pull the vLLM image by digest; with the watchdog setting on, install it and send a first heartbeat
  5 download  the weights, the HF token on stdin only for a repository that needs one, then checked gone; the
              step fails when the snapshot for the revision holds no .safetensors file
  6 vllm      start vLLM with its key on stdin, wait for /health (failing at once when the container crash-loops
              or has stopped, looked at every CRASH_EVERY), read what it serves
  7 check     a connect launch: the full probe-1 through ProbeJobs, started once the serving is ready; a batch's
              relaunch: probe-1 checks 1-3, which must not fail where the endpoint's last full probe passed
Every step bills, so a failed step leaves the instance on (status failed) for retry() from that step or terminate().

The monitor (start()) is one thread. Its first pass is the app opening again (design §8.4), for the servings the rows held
when the manager was made: a terminate left pending is sent first; then each one's instance is looked up in Lambda (gone:
the serving ends; active: a ready or lost one reconnects, one cut off mid-launch resumes its step; booting: it waits up to
BOOT_LIMIT; Lambda not answering or no key: unknown); and instances tagged with this install that no serving row knows
become orphan notices. Then a tick every `interval` s, per live serving:
  - ready: /health through the tunnel; a dead tunnel or LOST_AFTER failed checks in a row make it lost, on_lost "paused",
    and a reconnect starts (§8.5: the Lambda status, ssh with the pinned host key, one vllm_restart when /health fails
    while ssh works, and then the server must be the recorded one: model, max_model_len, version and image digest)
  - every STATUS_EVERY: the Lambda status; an instance gone ends the serving and fires on_lost "gone"
  - the idle rule: ready, failed, stalled or lost and not in_use() for idle_minutes terminates it
  - with the watchdog on (ready or failed): a heartbeat every HEARTBEAT_EVERY and whenever in_use() flips; the
    worker says "1" itself when it retries or resumes a serving and every HEARTBEAT_EVERY of a download or of a wait
    for vLLM, and a suspend says "1" for what it keeps, as quit("keep") does
  - last_seen_at, which the next start compares with its clock (the kept_while_closed notice)
status() reports what the monitor last saw: it never calls Lambda or ssh (pre-flight F28).

Ending: terminate() writes terminating with terminate_pending first and clears it when Lambda confirms, so a terminate cut
off by a failure, a timeout or the engine's end is sent again (the next start, the wake, or the monitor every
STATUS_EVERY). stop() is the engine's shutdown and never terminates.

Locks (pre-flight F5): self._lock guards the in-memory state and nothing else. It is never held while calling the app
store, uses(), a callback, Lambda or ssh: state is reserved in memory under it and rows are written after. A worker counts
its row writes (and the launch request) in `busy`, so terminate() can wait for one in flight before it writes; once a
serving is ending, or the engine is stopping, nothing writes its row but the ending itself (terminate(), or the monitor
finding its instance gone). terminate() and abort() must never be called while holding ctx.app.lock: they wait for a row
write in flight, which needs that lock. self._settings_lock only keeps two settings applies apart: it may be held across
ssh and the store, and self._lock is taken inside it, never the other way round.

Keys: the Lambda key goes to LambdaClient (an Authorization header) and to watchdog_install's stdin, the HF token and
the vLLM key to ssh stdin only. Remote output is redacted with every key the engine knows, the instance IP and anything
shaped like an API key before it is stored. A view, a notice and status() never carry the IP, the host key or a key.
"""
from __future__ import annotations

import http.client
import json
import math
import os
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

from . import lambda_api, lambda_ssh
from .agentdojo_sched import redact as mask_keys
from .endpoints import is_lambda, provider_for
from .hf_check import DOWNLOAD_EXCLUDE
from .lambda_api import LambdaClient, LambdaError
from .lambda_ssh import Remote, SshError
from .probe import quick_regressions, run_probe

VLLM_VERSION = "0.34.0"
IMAGE = "vllm/vllm-openai@sha256:20fdb089454afbb324efa4110a2c025ff7b27cc1a086e07aa580b18df8ad1ce1"  # multi-arch index
IMAGE_FAMILY = "lambda-stack-24-04"
STEP_NAMES = ("launch", "boot", "ssh", "prepare", "download", "vllm", "check")
STEP_STATUS = ("launching", "booting", "connecting", "preparing", "downloading", "starting", "checking")
BOOT_POLL = 10.0
BOOT_LIMIT = 900.0
SSH_WAIT = 180.0
HEALTH_LIMIT = 1200.0
CRASH_EVERY = 30.0  # seconds between two looks at the vLLM container while /health does not answer yet (L2)
CRASH_RESTARTS = 3  # restarts of the container (--restart unless-stopped) that mean it crash-loops: vllm_failed at once
# The CUDA IMAGE is built on (v0.34.0: CUDA 13.0.2, NVIDIA_REQUIRE_CUDA cuda>=13.0). CUDA 13.0 runs natively on driver
# R580 and later; below R580 the container needs CUDA forward compatibility (compat); below R535 it cannot run, so step
# 4 refuses it. A bump of IMAGE to another CUDA must change these three together (R-P4-22: v0.35.0 is built on CUDA
# 13.2.1, which needs R595, while Lambda's lambda-stack-24-04 ships R580; forward compatibility is not to be relied on).
IMAGE_CUDA = (13, 0)
DRIVER_COMPAT = 580
DRIVER_MIN = 535
PROGRESS_EVERY = 10.0
PURPOSES = ("connect", "batch")
GONE = ("terminated", "terminating", "preempted")
PULL_LIMIT = 3600.0
DOWNLOAD_LIMIT = 6 * 3600.0
STEP_LIMIT = 120.0  # any other remote step
HTTP_TIMEOUT = 5.0  # /health and the other reads through the tunnel
JOIN_WAIT = 5.0
LOG_LIMIT = 4000
ERROR_LIMIT = 300
# the monitor
LOST_AFTER = 2  # failed /health checks in a row
STATUS_EVERY = 60.0  # seconds between two Lambda status reads of one serving
HEARTBEAT_EVERY = 300.0  # seconds between two watchdog heartbeats while nothing changes
TYPES_TTL = 10.0  # the GPU table is read from Lambda at most this often (a launch reads it fresh)
QUIT_WAIT = 10.0  # quit() and the sleep's terminates finish within this
SLEEP_HOLD = 120.0  # after a suspend, reconnects wait for the resume at most this long (a wake whose signal was missed)
IDLE_STATES = ("ready", "failed", "stalled", "lost")  # the idle rule ends these when nothing uses them (R-P4-9: a lost
#                                                       one too, e.g. ssh blocked while Lambda says active)
BEAT_STATES = ("ready", "failed")  # with the watchdog on, these get heartbeats (a failed one past step 4 has it too)
TELL_ON_END = ("user", "stopped", "quit", "gone")  # end reasons that fire on_lost "gone" (F6): a batch relaunches only
#                                                   when the user resumes it; idle and sleep ends had no batch to tell
API_STATES = ("unreachable", "key_rejected", "blocked")  # Lambda answers that say nothing of the instances (status())
_GONE_SEEN = GONE + ("not_found",)  # lambda_status values that mean the instance no longer bills
_FACTS = ("model", "max_model_len", "version", "image_digest")  # what a reconnect checks against step 6's record
# what the manager mirrors in memory from a serving's row
_MIRROR = ("status", "step", "steps", "instance_id", "ip", "host_key", "local_port", "gpus", "compat", "launched_at",
           "watchdog", "idle_since", "lambda_status", "reason", "terminate_pending")
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # the tunnel is local: never through a proxy


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _epoch(value) -> Optional[float]:
    """Seconds since the epoch from a number or an ISO 8601 text (Z or an offset; a naive time is UTC); None if neither."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    if text[-1:] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    text = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], text, count=1)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def cost_cents(price_cents_per_hour: int, first_healthy, until) -> float:
    """What a serving cost from first_healthy to until (ISO text or epoch seconds): whole minutes, rounded up; 0.0
    before first_healthy."""
    start, end = _epoch(first_healthy), _epoch(until)
    if start is None or end is None or end <= start:
        return 0.0
    return math.ceil(round(end - start, 6) / 60) * price_cents_per_hour / 60


def _int(value) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _driver_major(driver) -> Optional[int]:
    m = re.match(r"\s*(\d+)", driver or "")
    return int(m.group(1)) if m else None


def _get(url: str, key: str) -> Tuple[Optional[int], bytes]:
    """(HTTP status, body) of a GET through the tunnel with the vLLM key; (None, b"") when nothing answered."""
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key})
    try:
        with _OPENER.open(req, timeout=HTTP_TIMEOUT) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        e.close()
        return e.code, b""
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
        return None, b""


def _json(body: bytes) -> dict:
    try:
        data = json.loads(body.decode("utf-8"))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _get_json(url: str, key: str) -> dict:
    status, body = _get(url, key)
    return _json(body) if status == 200 else {}


def _no_uses(endpoint_id: str) -> dict:
    """uses() until the runner gives its own (Task 11): no batch and no AgentDojo job counts."""
    return {"batches": 0, "paused_only": False, "agentdojo": 0}


def _billable(row: dict) -> bool:
    """It has an instance, is not ended, and Lambda has not said the instance is gone."""
    return bool(row["instance_id"]) and row["status"] != "ended" and row.get("lambda_status") not in _GONE_SEEN


def _prior_status(row: dict) -> str:
    """What an `unknown` serving was before Lambda could not be asked, from its steps: failed or stalled (a failed
    step), ready (all seven done) or the step it was in."""
    steps = row["steps"]
    if any(s["status"] == "fail" for s in steps):
        return "stalled" if row["reason"] == "stalled" else "failed"
    if steps and steps[-1]["status"] == "done":
        return "ready"
    return STEP_STATUS[min(max(int(row["step"] or 1), 1), len(STEP_NAMES)) - 1]


class _StepFail(Exception):
    """A step that failed: the serving becomes `status` (failed, or stalled) with reason `code`."""

    def __init__(self, code: str, detail: Optional[dict] = None, status: str = "failed"):
        super().__init__(code)
        self.code, self.detail, self.status = code, detail, status


class _Cancelled(Exception):
    """The serving is ending, or the engine is shutting down: the worker stops where it is."""


class _Tracked:
    """The LambdaClient, telling the manager how each call went, for status()["lambda"]: answered, unreachable, the key
    refused, or the request blocked in front of the API. Only the calls the manager makes."""

    def __init__(self, client: LambdaClient, note: Callable[[Optional[str]], None]):
        self._client, self._note = client, note

    def _call(self, _method, *args, **kwargs):
        try:
            out = getattr(self._client, _method)(*args, **kwargs)
        except LambdaError as e:
            self._note(e.code)
            raise
        self._note(None)
        return out

    def instance_types(self):
        return self._call("instance_types")

    def launch(self, **kwargs):
        return self._call("launch", **kwargs)

    def instance(self, instance_id):
        return self._call("instance", instance_id)

    def instances(self):
        return self._call("instances")

    def terminate(self, instance_ids):
        return self._call("terminate", instance_ids)

    def ensure_ssh_key(self, name, public_key):
        return self._call("ensure_ssh_key", name, public_key)


class _Live:
    """What the manager keeps in memory about a live serving; the row stays the record."""

    def __init__(self, row: dict):
        self.id = row["id"]
        self.endpoint_id = row["endpoint_id"]
        self.purpose = row["purpose"]
        self.instance_type = row["instance_type"]
        self.region = row["region"]
        for name in _MIRROR:
            setattr(self, name, row.get(name))
        self.steps = [dict(s) for s in row["steps"]]
        self.tunnel = None
        self.thread = None  # the launch worker, or a reconnect
        self.cancel = threading.Event()  # stop working: terminate() and stop() set it
        self.ending = False  # terminate() owns the row from now on: nothing else writes it
        self.terminating = False  # a terminate() call is running for it
        self.working = False  # a worker or a reconnect runs, or is about to
        self.busy = 0  # row writes, or the launch request, in flight
        self.carried = False  # it was live when the manager was made: the monitor's first pass reattaches it
        self.closed_since = None  # a carried serving's last_seen_at, until its notice is decided
        self.fails = 0  # failed /health checks in a row
        self.status_at: Optional[float] = None  # time.monotonic() of the monitor's last Lambda status read
        self.beat_at: Optional[float] = None  # time.monotonic() of the last heartbeat sent (or tried)
        self.beat_ok = False  # the last one tried arrived
        self.beat_running: Optional[bool] = None  # what the last heartbeat that arrived said
        self.wait_since: Optional[float] = None  # clock time a reconnect first found the instance not active
        self.restarted = False  # this lost spell has had its one vllm_restart


class LambdaManager:
    def __init__(self, ctx, *, interval: float = 5.0, boot_poll: float = BOOT_POLL, clock=time.time,
                 uses: Optional[Callable[[str], dict]] = None):
        self.ctx = ctx
        self.interval = interval  # the monitor's tick
        self.boot_poll = boot_poll
        self.progress_every = PROGRESS_EVERY
        self.clock = clock
        # uses(endpoint_id) -> {"batches", "paused_only", "agentdojo"}: what keeps a serving in use besides a probe.
        # The runner sets its own (Task 11). Called without any lock of the manager's.
        self.uses = uses or _no_uses
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._settings_lock = threading.Lock()
        self._live: Dict[str, _Live] = {}
        self._by_endpoint: Dict[str, Optional[str]] = {}  # endpoint id -> its live serving (None: one is being made)
        self._callbacks: Dict[str, list] = {"ready": [], "lost": [], "failed": []}
        self._relaunch: set = set()  # endpoints demand() found ending: launched again once that serving has ended
        self._client_key: Optional[str] = None
        self._client_obj: Optional[_Tracked] = None
        self._ssh_key_cache: Optional[dict] = None
        self._stopped = False
        self._halt = threading.Event()
        self._monitor_thread: Optional[threading.Thread] = None
        self._children = lambda_ssh.Children()  # every ssh the manager runs, for stop() to end
        self._api: Tuple[Optional[str], str] = (None, "ok")  # (the key it was seen with, ok or one of API_STATES)
        self._fingerprint: Tuple[Optional[str], Optional[str]] = (None, None)  # (public key text, its fingerprint)
        self._notices: List[dict] = []
        self._orphans_done = False
        self._orphans_at: Optional[float] = None
        self._key_seen: Optional[str] = None
        self._asleep_at: Optional[float] = None  # clock time of the last suspend, until the resume
        self.checks: Dict[str, dict] = {}  # repo -> its last Hugging Face check (the routes set it; endpoints need it)
        self._types_cache: Optional[tuple] = None  # (key, monotonic time, types, fetched_at)
        for row in ctx.app.servings(live=True):  # the rows only: no network until something asks
            live = _Live(row)
            live.carried = True
            self._live[live.id] = live
            self._by_endpoint.setdefault(live.endpoint_id, live.id)

    # --- callbacks --------------------------------------------------------------------------------------------
    def on_ready(self, cb):
        """cb(endpoint_id) when a serving becomes ready (a launch, or a reconnect)."""
        self._add("ready", cb)

    def on_lost(self, cb):
        """cb(endpoint_id, code): "paused" when the tunnel or vLLM stopped answering (or the laptop sleeps) and a
        reconnect follows; "gone" when the serving ended under a batch: its instance is gone, or the user, abort() or
        quit ended it."""
        self._add("lost", cb)

    def on_failed(self, cb):
        """cb(endpoint_id, reason) when a launch step or a reconnect fails, or the boot stalls."""
        self._add("failed", cb)

    def _add(self, kind, cb):
        with self._lock:
            self._callbacks[kind].append(cb)

    def _fire(self, kind, *args):
        with self._lock:
            if self._stopped:
                return
            cbs = list(self._callbacks[kind])
        for cb in cbs:  # outside the lock: a callback may call back in
            try:
                cb(*args)
            except Exception:  # noqa: BLE001  logged, never fatal
                traceback.print_exc(file=sys.stderr)

    # --- keys and clients ---------------------------------------------------------------------------------------
    def _secret_values(self, endpoint_id: str) -> List[str]:
        s = self.ctx.secrets
        return [v for v in (s.get("lambda"), s.get("huggingface"), s.get("endpoint:" + endpoint_id)) if v]

    def _client(self) -> _Tracked:
        """One client per Lambda key, so its pacing covers every thread; _StepFail without a key."""
        key = self.ctx.secrets.get("lambda")
        if not key:
            raise _StepFail("lambda_key_missing")
        with self._lock:
            if self._client_obj is None or self._client_key != key:
                self._client_key = key
                self._client_obj = _Tracked(LambdaClient(key), lambda code: self._note_api(key, code))
            return self._client_obj

    def _note_api(self, key: str, code: Optional[str]) -> None:
        # blocked: the CDN in front of the API refused the request, so nothing was learned either
        state = code if code in API_STATES else "ok"  # any other answer: Lambda answered
        with self._lock:
            self._api = (key, state)

    def _lambda_state(self) -> str:
        key = self.ctx.secrets.get("lambda")
        if not key:
            return "no_key"
        with self._lock:
            seen, state = self._api
        return state if seen == key else "ok"  # a new key has not been refused yet

    def _ssh_key(self) -> dict:
        with self._lock:
            cached = self._ssh_key_cache
        if cached is not None and os.path.exists(cached["path"]):
            return cached
        try:
            key = lambda_ssh.ensure_key(self.ctx.data_dir)
        except (SshError, OSError, ValueError):
            raise _StepFail("ssh_failed")
        with self._lock:
            self._ssh_key_cache = key
        return key

    # --- what the routes call ---------------------------------------------------------------------------------
    def launch(self, endpoint_id: str, *, instance_type: str, region: str, purpose: str = "connect") -> dict:
        """Start a serving of a Lambda endpoint; returns its view. LookupError for an unknown endpoint; ValueError
        not_lambda, lambda_key_missing, vllm_key_missing, hf_token_missing, serving_live, bad_instance_type, stopping,
        or a Lambda error code from reading the instance types. A refusal after the endpoint was reserved also comes as
        on_failed(endpoint_id, code): a demand() that found the reservation answered "preparing" and waits for it."""
        if purpose not in PURPOSES:
            raise ValueError("bad_purpose")
        endpoint = self.ctx.app.endpoint(endpoint_id)
        if endpoint is None:
            raise LookupError("not_found")
        config = self.ctx.app.lambda_endpoint(endpoint_id)
        if config is None or not is_lambda(endpoint):
            raise ValueError("not_lambda")
        if not self.ctx.secrets.get("lambda"):
            raise ValueError("lambda_key_missing")
        if not self.ctx.secrets.get("endpoint:" + endpoint_id):
            raise ValueError("vllm_key_missing")  # pre-flight F23: before anything bills, not at step 6
        if config["token_needed"] and not self.ctx.secrets.get("huggingface"):
            raise ValueError("hf_token_missing")  # the same for step 5's token
        replaced = self._reserve(endpoint_id)
        try:
            kind = self._instance_type(instance_type)
            if replaced is not None:
                self.ctx.app.update_serving(replaced.id, status="ended", ended_at=_iso(self.clock()),
                                            end_reason="replaced")
                replaced = None
            row = self.ctx.app.add_serving(endpoint_id, purpose=purpose, instance_type=instance_type,
                                           description=kind["description"], gpu=kind["gpu"], gpus=kind["gpus"],
                                           region=region, price_cents_per_hour=kind["price_cents_per_hour"],
                                           image_family=IMAGE_FAMILY)
        except BaseException as e:
            released = False
            with self._lock:  # nothing started: the endpoint is free again, or its failed serving is back as it was
                if self._by_endpoint.get(endpoint_id, "") is None:
                    released = True
                    if replaced is not None:
                        replaced.ending = False
                        self._live[replaced.id] = replaced
                        self._by_endpoint[endpoint_id] = replaced.id
                    else:
                        del self._by_endpoint[endpoint_id]
            if released:  # a demand that found the reservation answered "preparing": it hears the refusal (M2)
                code = str(e) if isinstance(e, ValueError) else e.code if isinstance(e, LambdaError) else "error"
                self._fire("failed", endpoint_id, code)
            raise
        live = _Live(row)
        with self._lock:
            stopped = self._stopped
            if stopped:  # stop() came while the types were read: no worker may start after the shutdown
                if self._by_endpoint.get(endpoint_id, "") is None:
                    del self._by_endpoint[endpoint_id]
            else:
                self._live[live.id] = live
                self._by_endpoint[endpoint_id] = live.id
                self._start_locked(live, 1)
        if stopped:
            try:
                self.ctx.app.update_serving(row["id"], status="ended", ended_at=_iso(self.clock()), end_reason="stopped")
            except Exception:  # noqa: BLE001  the store may be closing as well; the answer is the same
                traceback.print_exc(file=sys.stderr)
            raise ValueError("stopping")
        return self.view(row)

    def instance_types(self, *, fresh: bool = False) -> Tuple[list, str]:
        """(Lambda's GPU types, when they were read): from the last read of the same key when it is under TYPES_TTL old,
        unless `fresh`. ValueError lambda_key_missing, or the Lambda error's code (unreachable, key_rejected, ...)."""
        key = self.ctx.secrets.get("lambda")
        if not key:
            raise ValueError("lambda_key_missing")
        with self._lock:
            cached = self._types_cache
        if not fresh and cached and cached[0] == key and time.monotonic() - cached[1] < TYPES_TTL:
            return cached[2], cached[3]
        try:
            types = self._client().instance_types()
        except (_StepFail, LambdaError) as e:
            raise ValueError(e.code)
        fetched = _iso(self.clock())
        with self._lock:
            self._types_cache = (key, time.monotonic(), types, fetched)
        return types, fetched

    def terminate_orphan(self, instance_id: str) -> bool:
        """End an instance of this install that no serving knows (the orphan notice's 지금 끄기). LookupError for an
        instance Lambda does not have, one without this install's tag, or one a serving row knows (those end through
        their serving). True once it is gone (not found counts); False when Lambda cannot be reached, and the notice
        stays. ValueError with Lambda's code for any other refusal."""
        try:
            client = self._client()
            instance = client.instance(instance_id)
        except _StepFail as e:
            raise ValueError(e.code)
        except LambdaError as e:
            if e.code == "unreachable":
                return False
            raise ValueError(e.code)
        install = lambda_ssh.install_id(self.ctx.data_dir)
        if instance is None or (instance.get("tags") or {}).get("klassify-install") != install \
                or any(r["instance_id"] == instance_id for r in self.ctx.app.servings()):
            raise LookupError("not_found")
        try:
            client.terminate([instance_id])
        except LambdaError as e:
            if e.code == "unreachable":
                return False
            if e.code != "not_found":
                raise ValueError(e.code)
        with self._lock:
            self._notices = [n for n in self._notices if n["id"] != "orphan-" + instance_id]
        return True

    def _reserve(self, endpoint_id: str) -> Optional[_Live]:
        """Claim the endpoint for a new serving, or ValueError("serving_live"). A serving that failed before it had an
        instance (no stock at step 1, then back to the GPU table) bills nothing and is replaced: it is returned, out of
        the maps and ending (no retry), for launch() to end or, if the new serving never starts, put back."""
        with self._lock:
            if self._stopped:
                raise ValueError("stopping")
            replaced = None
            if endpoint_id in self._by_endpoint:
                sid = self._by_endpoint[endpoint_id]
                live = self._live.get(sid) if sid else None
                if live is None or not (live.status == "failed" and not live.instance_id and not live.working
                                        and not live.ending):
                    raise ValueError("serving_live")
                live.ending = True  # it has no worker to stop
                del self._live[sid]
                replaced = live
            self._by_endpoint[endpoint_id] = None
            return replaced

    def _instance_type(self, name: str) -> dict:
        try:
            client = self._client()
            types = client.instance_types()
        except _StepFail as e:
            raise ValueError(e.code)
        except LambdaError as e:
            raise ValueError(e.code)
        kind = next((t for t in types if t.get("name") == name), None)
        if kind is None or kind.get("price_cents_per_hour") is None:
            raise ValueError("bad_instance_type")
        return kind

    def retry(self, serving_id: str) -> dict:
        """Run a failed serving again from its failed step; returns its view. LookupError for a serving that is not
        live; ValueError not_failed, lambda_key_missing, vllm_key_missing or stopping."""
        with self._lock:
            live = self._live.get(serving_id)
        if live is None:
            raise LookupError("not_found")
        if not self.ctx.secrets.get("lambda"):
            raise ValueError("lambda_key_missing")
        if not self.ctx.secrets.get("endpoint:" + live.endpoint_id):
            raise ValueError("vllm_key_missing")
        with self._lock:
            if self._stopped:
                raise ValueError("stopping")
            if live.status != "failed" or live.working or live.ending:
                raise ValueError("not_failed")
            live.working = True  # no second retry from here on
            first = min(max(int(live.step or 1), 1), len(STEP_NAMES))
        if not self._run_from(live, first):
            raise ValueError("stopping" if self._stopped else "not_failed")
        return self.view(self.ctx.app.serving(serving_id))

    def demand(self, endpoint_id: str) -> Tuple[str, Optional[str]]:
        """What a batch (or an AgentDojo job) that needs the endpoint gets, as (state, reason):
          ("ready", None)          current() answers
          ("preparing", None)      a serving is live and on its way: being made, reattaching, reconnecting, a ready one
                                   whose tunnel the monitor has not found dead yet, or a failed one now retried from its
                                   failed step; or, with none live, one launched now with purpose "batch" on the last
                                   serving's GPU type, in its region, else in any region with stock (design §15.3)
          ("needs_gpu", "no_capacity")  that type has no stock anywhere, or the endpoint never had a serving: the user
                                   picks a GPU (the GPU table)
          ("failed", code)         a stalled serving ("stalled": it must be ended first), or Lambda or the launch refused
        A serving being ended (an idle or sleep end, a terminate Lambda has not confirmed) is "preparing": the endpoint
        is launched again, as above, once it has ended, and a refusal then comes as on_failed(endpoint_id, reason); a
        terminate that stays pending comes as on_failed(endpoint_id, "ending"). An end by the user, abort, quit or a
        gone instance launches nothing: on_lost "gone" tells the batch, which waits for the user (F6). Nothing here
        waits for a terminate.
        Never call it while holding ctx.app.lock or ctx.batches.cv: it may call Lambda and write serving rows."""
        if self.current(endpoint_id) is not None:
            return "ready", None
        with self._lock:
            if self._stopped:
                return "failed", "stopping"
            present = endpoint_id in self._by_endpoint
            sid = self._by_endpoint.get(endpoint_id)
            live = self._live.get(sid) if sid else None
            status = live.status if live is not None else None
            idle = live is not None and not live.working and not live.ending
            if live is not None and (live.ending or live.terminate_pending or status == "terminating"):
                self._relaunch.add(endpoint_id)  # _end launches again; under this lock, so no end slips between
                return "preparing", None
        if present:
            if status == "stalled":
                return "failed", "stalled"
            if status == "failed" and idle:
                try:
                    self.retry(live.id)
                except LookupError:
                    return "failed", "gone"  # it ended meanwhile
                except ValueError as e:
                    if str(e) != "not_failed":  # not_failed: another retry, or its end, took it first
                        return "failed", str(e)
            return "preparing", None
        return self._launch_again(endpoint_id)

    def launching(self, endpoint_id: str) -> bool:
        """Whether what the endpoint waits for is a launch or a retry, a wait each launch step bounds: a launch reserved
        or in steps 1-7, a failed serving being retried, or a relaunch after an end (demand()). False when it is ready,
        when nothing is live, or when it waits on a reconnect (lost, unknown, or ready with its tunnel down), which has
        no bound (R-P4-11a). Reads memory only."""
        with self._lock:
            if endpoint_id in self._relaunch:
                return True
            if endpoint_id not in self._by_endpoint:
                return False
            sid = self._by_endpoint[endpoint_id]
            if sid is None:
                return True  # reserved: its launch request is being made
            live = self._live.get(sid)
            if live is None or live.ending:
                return False
            return live.status in STEP_STATUS or (live.status == "failed" and live.working)

    def _relaunch_after_end(self, endpoint_id: str) -> None:
        """The serving a demand found ending has ended: launch again, in this thread of its own; a refusal is on_failed,
        as a demand's refusal would be. The endpoint stays in _relaunch until the launch is reserved or refused, so
        launching() holds through the gap."""
        try:
            state, reason = self._launch_again(endpoint_id)
        except Exception:  # noqa: BLE001  told as a failure: the held batch must not wait for nothing
            traceback.print_exc(file=sys.stderr)
            state, reason = "failed", "error"
        finally:
            with self._lock:
                self._relaunch.discard(endpoint_id)
        if state in ("needs_gpu", "failed"):
            self._fire("failed", endpoint_id, reason or state)

    def _launch_again(self, endpoint_id: str) -> Tuple[str, Optional[str]]:
        rows = self.ctx.app.servings(endpoint_id)
        if not rows:
            return "needs_gpu", "no_capacity"
        last = rows[-1]
        try:
            types, _ = self.instance_types(fresh=True)
        except ValueError as e:
            return "failed", str(e)
        kind = next((t for t in types if t.get("name") == last["instance_type"]), None)
        regions = (kind or {}).get("regions") or []
        if not regions:
            return "needs_gpu", "no_capacity"
        region = last["region"] if last["region"] in regions else regions[0]
        try:
            self.launch(endpoint_id, instance_type=last["instance_type"], region=region, purpose="batch")
        except LookupError:
            return "failed", "endpoint_not_found"
        except ValueError as e:
            if str(e) == "serving_live":  # another demand launched it first
                return "preparing", None
            return "failed", str(e)
        return "preparing", None

    def _run_from(self, live: _Live, first: int, steps: Optional[list] = None) -> bool:
        """Start live's worker at step `first`; the caller has set live.working. False, with working cleared, when the
        serving began ending or the engine began stopping meanwhile (a row that already says the step runs is resumed
        from it by the next start, F12)."""
        steps = [dict(s) for s in (steps if steps is not None else live.steps)]
        steps[first - 1] = {"n": first, "status": "run", "seconds": None, "detail": None}
        saved = False
        try:  # idle_since goes: the idle wait starts again once it is ready, failed or stalled again (M1)
            saved = self._save(live, status=STEP_STATUS[first - 1], step=first, steps=steps, reason=None,
                               idle_since=None)
        finally:
            with self._lock:
                started = saved and not self._stopped and not live.ending
                if started:
                    self._start_locked(live, first)
                else:
                    live.working = False
        return started

    def _start_locked(self, live: _Live, first: int) -> None:
        live.working = True
        live.thread = threading.Thread(target=self._work, args=(live, first), name="lambda-serving-" + live.id,
                                       daemon=True)
        live.thread.start()

    def current(self, endpoint_id: str) -> Optional[Tuple[str, str]]:
        """(serving_id, "http://127.0.0.1:<port>/v1") while the endpoint's serving is ready and its tunnel is up."""
        with self._lock:
            sid = self._by_endpoint.get(endpoint_id)
            live = self._live.get(sid) if sid else None
            if live is None or live.status != "ready" or not live.local_port:
                return None
            if live.tunnel is None or not live.tunnel.alive():
                return None
            return live.id, "http://127.0.0.1:%d/v1" % live.local_port

    def abort(self, serving_id: str) -> bool:
        """The user's 중단: the worker stops and the instance is terminated, end_reason "stopped". Never call it while
        holding ctx.app.lock (see terminate())."""
        return self.terminate(serving_id, reason="stopped")

    def terminate(self, serving_id: str, *, reason: str, wait: Optional[float] = None) -> bool:
        """End a serving: stop its worker, close its tunnel, terminate its instance through Lambda, mark it ended with
        end_reason and remove its known_hosts. With reason user, stopped or quit, on_lost(endpoint_id, "gone") fires
        once it is ended (F6). True once it is ended; LookupError for an unknown serving.

        The row says terminating with terminate_pending until Lambda confirms: when Lambda cannot be told this returns
        False and the terminate is sent again later (the next start, the wake, or the monitor every STATUS_EVERY).
        A launch request in flight is waited for at most `wait` s (QUIT_WAIT when None); after that the instance it
        makes is terminated as soon as the request returns, and this returns False.

        Never call it while holding ctx.app.lock: it waits for the serving's row write in flight, which needs that
        lock."""
        wait = QUIT_WAIT if wait is None else max(0.0, float(wait))
        claimed = self._claim(serving_id, wait)
        if claimed is None:
            row = self.ctx.app.serving(serving_id)
            if row is None:
                raise LookupError("not_found")
            if row["status"] == "ended":
                return True
            live, tunnel, handed = None, None, False
            instance_id, endpoint_id = row["instance_id"], row["endpoint_id"]
        else:
            live, tunnel, handed = claimed
            instance_id, endpoint_id = live.instance_id, live.endpoint_id
        try:
            if tunnel is not None:
                tunnel.close()
            self.ctx.app.update_serving(serving_id, status="terminating", end_reason=reason, terminate_pending=True)
            if live is not None:
                with self._lock:
                    live.status, live.terminate_pending = "terminating", True
        except BaseException:
            self._released(live)
            raise
        if handed:  # the launch request is still out: what it makes is terminated as soon as it returns
            threading.Thread(target=self._terminate_after_launch, args=(live, reason),
                             name="lambda-terminate-" + serving_id, daemon=True).start()
            return False
        return self._finish(serving_id, endpoint_id, instance_id, reason, live)

    def _claim(self, serving_id: str, wait: float):
        """(live, its tunnel, whether a write or the launch request is still in flight after `wait` s) with the
        serving marked ending and its worker cancelled; None for a serving not in memory (or ended by another terminate
        that this one waited for)."""
        with self._cond:
            live = self._live.get(serving_id)
            if live is None:
                return None
            deadline = time.monotonic() + wait
            while live.terminating and self._live.get(serving_id) is live:  # another one runs: its answer first
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._cond.wait(left)
            if self._live.get(serving_id) is not live:
                return None
            live.ending = True
            live.terminating = True
            live.cancel.set()
            while live.busy:  # a row write, or the launch request, in flight: after it, instance_id is known
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._cond.wait(left)
            tunnel, live.tunnel = live.tunnel, None
            return live, tunnel, live.busy > 0

    def _released(self, live: Optional[_Live]) -> None:
        if live is not None:
            with self._cond:
                live.terminating = False
                self._cond.notify_all()

    def _terminate_after_launch(self, live: _Live, reason: str) -> None:
        try:
            with self._cond:
                while live.busy:
                    self._cond.wait()
                instance_id = live.instance_id
            self._finish(live.id, live.endpoint_id, instance_id, reason, live)
        except Exception:  # noqa: BLE001  the row says terminate_pending: the next pass sends it again
            traceback.print_exc(file=sys.stderr)
            self._released(live)

    def _finish(self, serving_id: str, endpoint_id: str, instance_id: Optional[str], reason: str,
                live: Optional[_Live]) -> bool:
        """Lambda terminate, then ended; False (terminate_pending stays) when Lambda could not be told."""
        try:
            if instance_id:
                try:
                    self._client().terminate([instance_id])
                except (LambdaError, _StepFail) as e:
                    if getattr(e, "code", None) != "not_found":  # not found: already gone, which is what we want
                        with self._lock:
                            wanted = endpoint_id in self._relaunch
                            self._relaunch.discard(endpoint_id)
                        if wanted:  # a batch held for it waits on this end: it stops waiting (demand())
                            self._fire("failed", endpoint_id, "ending")
                        return False
            self._end(serving_id, endpoint_id, reason)
            return True
        finally:
            self._released(live)

    def _end(self, serving_id: str, endpoint_id: str, reason: str, *, ended_at: Optional[float] = None,
             lambda_status: Optional[str] = None) -> bool:
        """The serving is over: the row says ended (once), its known_hosts goes, memory forgets it, and for a reason in
        TELL_ON_END on_lost "gone" fires. False when the row already said ended."""
        row = self.ctx.app.serving(serving_id)
        already = row is not None and row["status"] == "ended"
        if not already:
            fields = {"status": "ended", "ended_at": _iso(self.clock() if ended_at is None else ended_at),
                      "end_reason": reason, "terminate_pending": False}
            if lambda_status:
                fields["lambda_status"] = lambda_status
            self.ctx.app.update_serving(serving_id, **fields)
        try:
            os.remove(self._known_hosts(serving_id))
        except OSError:
            pass
        with self._cond:
            self._live.pop(serving_id, None)
            wanted = False
            if self._by_endpoint.get(endpoint_id) == serving_id:
                del self._by_endpoint[endpoint_id]
                wanted = endpoint_id in self._relaunch and not self._stopped
                if not wanted or reason in TELL_ON_END:
                    self._relaunch.discard(endpoint_id)  # else _relaunch_after_end clears it
            self._cond.notify_all()
        if reason in TELL_ON_END:  # F6: launched again only when the user resumes
            if not already or wanted:
                self._fire("lost", endpoint_id, "gone")
        elif wanted:  # an idle or sleep end under a batch's demand: launched again, never in the ending thread
            threading.Thread(target=self._relaunch_after_end, args=(endpoint_id,), name="lambda-relaunch-" + endpoint_id,
                             daemon=True).start()
        return not already

    def keep(self, serving_id: str) -> dict:
        """더 켜 두기: the idle wait starts again from now. LookupError for a serving that is not live."""
        with self._lock:
            live = self._live.get(serving_id)
        if live is None or live.ending or not self._save(live, idle_since=_iso(self.clock())):
            raise LookupError("not_found")
        return self.view(self.ctx.app.serving(serving_id))

    def in_use(self, endpoint_id: str) -> bool:
        """A probe of the endpoint runs, or uses() counts a batch or an AgentDojo job on it."""
        return self._usage(endpoint_id)[0]

    def _usage(self, endpoint_id: str) -> Tuple[bool, bool]:
        """(in use, kept only for paused batches)."""
        probe = self.ctx.app.probe_active(endpoint_id)
        try:
            u = self.uses(endpoint_id) or {}
        except Exception:  # noqa: BLE001  if it cannot be counted, it counts as used: nothing is ended on a guess
            traceback.print_exc(file=sys.stderr)
            return True, False
        batches, agentdojo = bool(u.get("batches")), bool(u.get("agentdojo"))
        return probe or batches or agentdojo, batches and bool(u.get("paused_only")) and not probe and not agentdojo

    def suspect(self, endpoint_id: str) -> None:
        """A request to the endpoint failed the way a dead server does: one /health check now, in a thread, which counts
        toward LOST_AFTER like the monitor's own."""
        with self._lock:
            sid = self._by_endpoint.get(endpoint_id)
            live = self._live.get(sid) if sid else None
            if live is None or live.status != "ready" or live.ending or self._stopped:
                return
        threading.Thread(target=self._check_health, args=(live,), name="lambda-suspect-" + live.id, daemon=True).start()

    def stop(self) -> None:
        """The engine's shutdown: the monitor stops, workers stop where they are (their ssh children are ended),
        tunnels close. Nothing is terminated, and nothing writes a serving row afterwards but a terminate in flight."""
        with self._lock:
            self._stopped = True
            self._halt.set()
            lives = list(self._live.values())
            for live in lives:
                live.cancel.set()
            monitor = self._monitor_thread
        self._children.end_all()
        deadline = time.monotonic() + JOIN_WAIT
        for thread in [monitor] + [live.thread for live in lives]:
            if thread is not None and thread is not threading.current_thread():
                thread.join(max(0.0, deadline - time.monotonic()))
        for live in lives:
            with self._lock:
                tunnel, live.tunnel = live.tunnel, None
            if tunnel is not None:
                tunnel.close()

    # --- the monitor --------------------------------------------------------------------------------------------
    def start(self) -> None:
        """Run the monitor: its first pass now (the app opening again), then a tick every `interval` s. A no-op once
        running or stopped."""
        with self._lock:
            if self._monitor_thread is not None or self._stopped:
                return
            self._monitor_thread = threading.Thread(target=self._monitor, name="lambda-monitor", daemon=True)
            self._monitor_thread.start()

    def _monitor(self) -> None:
        try:
            self._first_pass()
        except Exception:  # noqa: BLE001  the monitor keeps looking
            traceback.print_exc(file=sys.stderr)
        while not self._halt.wait(self.interval):
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                traceback.print_exc(file=sys.stderr)

    def _lives(self) -> List[_Live]:
        with self._lock:
            return list(self._live.values())

    def _first_pass(self) -> None:
        """Design §8.4, for the servings this manager found in the rows: a pending terminate first, then each instance
        looked up in Lambda, then this install's instances no row knows."""
        carried = [live for live in self._lives() if live.carried]
        key = self.ctx.secrets.get("lambda")
        with self._lock:
            self._key_seen = key
        for live in carried:
            if self._halt.is_set():
                return
            if live.terminate_pending or live.status == "terminating":
                self._retry_terminate(live, notice=True)
        for live in carried:
            if self._halt.is_set():
                return
            if live.ending or live.working:
                continue
            row = self.ctx.app.serving(live.id)
            live.closed_since = row["last_seen_at"] or row["launched_at"]
            live.status_at = time.monotonic()
            self._reattach(live, row)
        if key and not self._halt.is_set():
            self._scan_orphans()

    def _retry_terminate(self, live: _Live, notice: bool) -> bool:
        row = self.ctx.app.serving(live.id)
        if row is None:
            return False
        ok = self.terminate(live.id, reason=row["end_reason"] or "stopped")
        if ok and notice:
            self._add_notice("terminated_pending", row=row,
                             spent_total_cents=cost_cents(row["price_cents_per_hour"], row["first_healthy"],
                                                          self.clock()))
        return ok

    def _reattach(self, live: _Live, row: dict) -> None:
        """A serving whose instance the app has not been watching: look it up in Lambda and go on from what the row says.
        Lambda not answering, or no key: unknown, looked at again later."""
        if not row["instance_id"]:
            if row["status"] in STEP_STATUS:  # cut off before the launch request returned: an instance it made is an
                self._fail_at(live, 1, _StepFail("interrupted"))  # orphan, found by its tag
            return
        try:
            inst = self._client().instance(row["instance_id"])
        except (_StepFail, LambdaError):
            if row["status"] != "unknown":
                self._save(live, status="unknown")
            return
        if inst is None or inst.get("status") in GONE:
            self._gone(live, (inst or {}).get("status") or "not_found")
            return
        now = self.clock()
        since = self._closed_since(live, now)
        if since is not None:
            self._add_notice("kept_while_closed", row=row, **self._spent(row, since, now))
        prior = _prior_status(row) if row["status"] == "unknown" else row["status"]
        status = inst.get("status")
        if prior in STEP_STATUS:  # cut off mid-launch (F12): its worker goes on from the recorded step, as retry does
            first = max(int(row["step"] or 1), 2)  # it has an instance: step 1 is done
            if status != "active":
                first = 2
            self._resume(live, first)
        elif prior in ("ready", "lost"):
            self._save(live, status="lost", lambda_status=status, idle_since=None)
            self._start_reconnect(live)
        else:  # failed or stalled: so it stays, and the idle rule runs from now (§8.4)
            self._save(live, status=prior, lambda_status=status, idle_since=None)

    def _resume(self, live: _Live, first: int) -> None:
        with self._lock:
            if live.working or live.ending or self._stopped:
                return
            live.working = True
        steps = [dict(s) for s in live.steps]
        if steps[0]["status"] != "done":
            steps[0] = {"n": 1, "status": "done", "seconds": None, "detail": {"instance_id": live.instance_id}}
        for n in range(first + 1, len(STEP_NAMES) + 1):
            steps[n - 1] = {"n": n, "status": "wait", "seconds": None, "detail": None}
        self._run_from(live, first, steps)

    def _closed_since(self, live: _Live, now: float) -> Optional[float]:
        """When the app last saw a carried serving, if that is long enough ago to tell (3 ticks); used once."""
        since = _epoch(live.closed_since)
        live.closed_since = None
        if since is None or now - since < 3 * self.interval:
            return None
        return since

    @staticmethod
    def _spent(row: dict, since: float, end: float) -> dict:
        """A notice's minutes_closed, spent_closed_cents and spent_total_cents, from `since` to `end` (counted on the
        stored timestamps' microseconds, as everything else that reads the row counts them)."""
        price, first = row["price_cents_per_hour"], _epoch(row["first_healthy"])
        since, end = _epoch(_iso(since)), _epoch(_iso(end))
        return {"minutes_closed": math.ceil(round(max(0.0, end - since), 6) / 60),
                "spent_closed_cents": cost_cents(price, max(since, first), end) if first is not None else 0.0,
                "spent_total_cents": cost_cents(price, first, end)}

    def _gone(self, live: _Live, lambda_status: str) -> None:
        """Lambda says the instance is gone: the serving ends (end_reason gone) and on_lost "gone" fires. For a carried
        serving, the notice says how: the watchdog's limit, or kept while closed until an end that is known."""
        claimed = self._claim(live.id, QUIT_WAIT)
        if claimed is None:
            return
        tunnel = claimed[1]
        try:
            if tunnel is not None:
                tunnel.close()
            row = self.ctx.app.serving(live.id)
            end = self._gone_notice(live, row, self.clock()) if live.closed_since is not None else None
            self._end(live.id, live.endpoint_id, "gone", ended_at=end, lambda_status=lambda_status)
        finally:
            self._released(live)

    def _gone_notice(self, live: _Live, row: dict, now: float) -> Optional[float]:
        """Add the notice for a carried serving whose instance is gone; returns when it ended, when that is known."""
        settings = self.ctx.app.lambda_settings()
        hours, idle = settings["watchdog_hours"], settings["idle_minutes"]
        beat = _epoch(row["last_heartbeat_at"])
        since = self._closed_since(live, now)
        if row["watchdog"] and row["heartbeat_running"] and beat is not None and hours is not None \
                and now - beat >= hours * 3600:
            end = beat + hours * 3600
            spent = self._spent(row, since, end) if since is not None and end > since else {}
            self._add_notice("watchdog_ended", row=row, hours_limit=hours, **spent)
            return end
        end = None  # the watchdog's idle rule ended it, when the last heartbeat said nothing ran
        if row["watchdog"] and row["heartbeat_running"] is False and beat is not None and idle is not None \
                and beat + idle * 60 <= now:
            end = beat + idle * 60
        if since is not None:
            self._add_notice("kept_while_closed", row=row,
                             **(self._spent(row, since, end) if end is not None and end > since else {}))
        return end

    def _scan_orphans(self) -> None:
        """Instances tagged klassify-install=<this install> that no serving row knows: an orphan notice each. Nothing
        here terminates, and an instance without this install's tag is never touched."""
        with self._lock:
            self._orphans_at = time.monotonic()
        try:
            instances = self._client().instances()
        except (_StepFail, LambdaError):
            return
        install = lambda_ssh.install_id(self.ctx.data_dir)
        known = {r["instance_id"] for r in self.ctx.app.servings() if r["instance_id"]}
        for inst in instances:
            if (inst.get("tags") or {}).get("klassify-install") != install or inst.get("id") in known \
                    or inst.get("status") in GONE:
                continue
            self._add_notice("orphan", instance=inst)
        with self._lock:
            self._orphans_done = True

    def tick(self) -> None:
        """One monitor pass over the live servings (the monitor runs one every `interval` s)."""
        if self._halt.is_set():
            return
        now, mono = _epoch(_iso(self.clock())), time.monotonic()  # to the microsecond, as the rows store it
        settings = self.ctx.app.lambda_settings()
        key = self.ctx.secrets.get("lambda")
        with self._lock:
            lives = list(self._live.values())
            if key != self._key_seen:  # a key set or changed: look at everything again now
                self._key_seen = key
                for live in lives:
                    live.status_at = None
            orphans = key and not self._orphans_done and (self._orphans_at is None
                                                          or mono - self._orphans_at >= STATUS_EVERY)
        if orphans:
            self._scan_orphans()
        for live in lives:
            if self._halt.is_set():
                return
            try:
                self._watch(live, now, mono, settings, key)
            except _Cancelled:
                pass
            except Exception:  # noqa: BLE001  one serving's trouble must not stop the others' watch
                traceback.print_exc(file=sys.stderr)

    def _status_due(self, live: _Live, mono: float) -> bool:
        if live.status_at is not None and mono - live.status_at < STATUS_EVERY:
            return False
        live.status_at = mono
        return True

    def _watch(self, live: _Live, now: float, mono: float, settings: dict, key: Optional[str]) -> None:
        with self._lock:
            ending, pending, terminating = live.ending, live.terminate_pending, live.terminating
            status, working = live.status, live.working
        if ending:  # a terminate Lambda did not take: sent again every STATUS_EVERY
            if pending and not terminating and key and self._status_due(live, mono):
                self._retry_terminate(live, notice=False)
            return
        if status == "unknown":
            if key and not working and self._status_due(live, mono):
                self._reattach(live, self.ctx.app.serving(live.id))
            self._save(live, last_seen_at=_iso(now))
            return
        if live.instance_id and key and self._status_due(live, mono) and self._instance_gone(live):
            return
        if status == "ready" and not working:
            if not self._check_health(live):
                return  # lost: the reconnect has started
        elif status == "lost" and not working:
            self._start_reconnect(live)
        use = None
        if status in IDLE_STATES and (not working or status == "lost"):  # a reconnect running does not hold it
            use = self.in_use(live.endpoint_id)
            since = _epoch(live.idle_since)
            if use:
                if since is not None:
                    self._save(live, idle_since=None)
            elif since is None:
                self._save(live, idle_since=_iso(now))
            elif settings["idle_minutes"] is not None and now - since >= settings["idle_minutes"] * 60:
                self.terminate(live.id, reason="idle")
                return
        if live.watchdog and status in BEAT_STATES and not working and live.ip:
            if use is None:
                use = self.in_use(live.endpoint_id)
            if self._beat_due(live, use, mono):
                self._heartbeat(live, use, settings)
        self._save(live, last_seen_at=_iso(now))

    @staticmethod
    def _beat_due(live: _Live, running: bool, mono: float) -> bool:
        """Every HEARTBEAT_EVERY, and at once when in_use() flipped (after a heartbeat that did not arrive, the flip is
        tried again every STATUS_EVERY, not every tick)."""
        if live.beat_at is None or mono - live.beat_at >= HEARTBEAT_EVERY:
            return True
        return live.beat_running != running and (live.beat_ok or mono - live.beat_at >= STATUS_EVERY)

    def _instance_gone(self, live: _Live) -> bool:
        """The Lambda status of a watched serving; True when it said gone (the serving has ended)."""
        try:
            inst = self._client().instance(live.instance_id)
        except (_StepFail, LambdaError):
            return False  # no answer is not an answer: the tunnel's own checks go on
        if inst is None or inst.get("status") in GONE:
            self._gone(live, (inst or {}).get("status") or "not_found")
            return True
        if inst.get("status") != live.lambda_status:
            self._save(live, lambda_status=inst.get("status"))
        return False

    def _check_health(self, live: _Live) -> bool:
        """One /health through the tunnel (HTTP_TIMEOUT); a dead tunnel counts as a failed check. False when this
        check made the serving lost."""
        with self._lock:
            tunnel, port = live.tunnel, live.local_port
        key = self.ctx.secrets.get("endpoint:" + live.endpoint_id)
        ok = bool(tunnel is not None and tunnel.alive() and key
                  and _get("http://127.0.0.1:%d/health" % port, key)[0] == 200)
        with self._lock:
            if live.status != "ready" or live.ending:
                return True
            live.fails = 0 if ok else live.fails + 1
            lost = live.fails >= LOST_AFTER
        if lost:
            self._lose(live)
            return False
        return True

    def _lose(self, live: _Live, reconnect: bool = True) -> bool:
        """ready -> lost: the tunnel closes, on_lost "paused" fires and (unless asleep) a reconnect starts."""
        with self._lock:
            if live.ending or live.status != "ready":
                return False
            live.status = "lost"  # current() answers None from now
            tunnel, live.tunnel = live.tunnel, None
            live.fails, live.restarted = 0, False
        if tunnel is not None:
            tunnel.close()
        self._save(live, status="lost")  # the idle clock carries on (R-P4-9)
        self._fire("lost", live.endpoint_id, "paused")
        if reconnect:
            self._start_reconnect(live)
        return True

    def _asleep_locked(self) -> bool:
        return self._asleep_at is not None and self.clock() - self._asleep_at < SLEEP_HOLD

    def _start_reconnect(self, live: _Live) -> None:
        with self._lock:
            if live.working or live.ending or self._stopped or self._asleep_locked():
                return
            live.working = True
            live.thread = threading.Thread(target=self._reconnect_work, args=(live,),
                                           name="lambda-serving-" + live.id, daemon=True)
            live.thread.start()

    def _reconnect_work(self, live: _Live) -> None:
        try:
            self._reconnect(live)
        except _Cancelled:
            pass
        except Exception:  # noqa: BLE001  it stays lost; the monitor tries again
            traceback.print_exc(file=sys.stderr)
        finally:
            with self._lock:
                live.working = False

    def _reconnect(self, live: _Live) -> None:
        """§8.5: back to ready on the same instance and the same server, or failed, or still lost (tried again by the
        next tick). A dead tunnel is never taken for a dead vLLM. Lambda is asked at most every STATUS_EVERY while it
        keeps saying active."""
        if live.lambda_status == "active" and live.ip and not self._status_due(live, time.monotonic()):
            inst = {"status": "active", "ip": live.ip}  # the monitor's own read, less than STATUS_EVERY ago
        else:
            try:
                inst = self._client().instance(live.instance_id)
            except (_StepFail, LambdaError):
                return
        if inst is None or inst.get("status") in GONE:
            self._gone(live, (inst or {}).get("status") or "not_found")
            return
        status = inst.get("status")
        if status != "active" or not inst.get("ip"):  # booting or unhealthy: wait, up to BOOT_LIMIT
            now = self.clock()
            if live.wait_since is None:
                live.wait_since = now
            elif now - live.wait_since >= BOOT_LIMIT:
                self._fail_at(live, 2, _StepFail("stalled", {"lambda_status": status}, status="stalled"))
            return
        live.wait_since = None
        if inst["ip"] != live.ip or status != live.lambda_status:
            self._put(live, ip=inst["ip"], lambda_status=status)
        remote = self._remote(live)
        try:
            remote.upload_script()  # the host key is checked here first
        except SshError as e:
            if e.code == "host_key_mismatch":
                self._fail_at(live, 3, _StepFail("host_key_mismatch"))
            return
        try:
            self._open_tunnel(live, remote)
        except _StepFail as f:
            if f.code == "host_key_mismatch":
                self._fail_at(live, 3, f)
            return
        key = self.ctx.secrets.get("endpoint:" + live.endpoint_id)
        if not key:
            self._fail_at(live, 6, _StepFail("vllm_key_missing"))
            return
        healthy = self._answers(live, key)
        if healthy is None:
            return
        if not healthy:  # ssh works and the tunnel is up, vLLM does not answer: restart it, once
            if not live.restarted:
                live.restarted = True
                res = remote.run("vllm_restart", timeout=STEP_LIMIT)
                if res.code == "host_key_mismatch":
                    self._fail_at(live, 3, _StepFail("host_key_mismatch"))
                    return
            try:
                healthy = self._wait_healthy(live, key, remote)
            except _StepFail as f:  # the container crash-loops or has stopped (L2)
                self._fail_at(live, 6, f)
                return
            if healthy is None:
                return
            if not healthy:
                self._fail_at(live, 6, self._vllm_failure(live, remote))
                return
        facts = self._facts(live, key, remote)
        if facts is None:
            return
        recorded = live.steps[5].get("detail") or {}
        changed = [name for name in _FACTS if facts[name] != recorded.get(name)]
        if changed:  # another server: a batch must not mix its answers with the recorded one's
            self._fail_at(live, 6, _StepFail("server_changed", {"changed": changed}))
            return
        with self._lock:
            tunnel = live.tunnel
            if tunnel is None or not tunnel.alive() or self._asleep_locked():  # asleep: the wake reconnects
                return
            if live.cancel.is_set():
                raise _Cancelled()
            live.status = "ready"
        self._put(live, status="ready", reason=None)  # idle_since carries on (a reattach cleared it already)
        with self._lock:
            live.fails, live.restarted, live.beat_at = 0, False, None  # a heartbeat goes out on the next tick
        self._apply_to(live, self.ctx.app.lambda_settings(), beat=False)  # the watchdog as the settings say now
        self._fire("ready", live.endpoint_id)

    def _tunnel_up(self, live: _Live):
        with self._lock:
            tunnel, port = live.tunnel, live.local_port
        return port if tunnel is not None and tunnel.alive() else None

    def _answers(self, live: _Live, key: str) -> Optional[bool]:
        """/health through the new tunnel, LOST_AFTER tries; None when the tunnel itself died."""
        for attempt in range(LOST_AFTER):
            port = self._tunnel_up(live)
            if port is None:
                return None
            if _get("http://127.0.0.1:%d/health" % port, key)[0] == 200:
                return True
            if attempt + 1 < LOST_AFTER and live.cancel.wait(self.boot_poll):
                raise _Cancelled()
        return False if self._tunnel_up(live) is not None else None

    def _wait_healthy(self, live: _Live, key: str, remote: Remote) -> Optional[bool]:
        """/health until HEALTH_LIMIT after a restart; None when the tunnel died meanwhile. Raises vllm_failed when the
        container crash-loops or has stopped (_crashed, every CRASH_EVERY)."""
        start = looked = self.clock()
        while True:
            port = self._tunnel_up(live)
            if port is None:
                return None
            if _get("http://127.0.0.1:%d/health" % port, key)[0] == 200:
                return True
            now = self.clock()
            if now - start >= HEALTH_LIMIT:
                return False if self._tunnel_up(live) is not None else None
            if now - looked >= CRASH_EVERY:
                looked = now
                crashed = self._crashed(live, remote)
                if crashed is not None:
                    raise crashed
            self._beat_while_working(live)
            if live.cancel.wait(self.boot_poll):
                raise _Cancelled()

    def _facts(self, live: _Live, key: str, remote: Remote) -> Optional[dict]:
        """What the server says it is (the _FACTS), or None when something did not answer."""
        port = self._tunnel_up(live)
        if port is None:
            return None
        base = "http://127.0.0.1:%d" % port
        repo = (self.ctx.app.lambda_endpoint(live.endpoint_id) or {}).get("repo")
        status, body = _get(base + "/v1/models", key)
        version_status, version_body = _get(base + "/version", key)
        if status is None or version_status is None:
            return None
        served = [m for m in _json(body).get("data") or [] if isinstance(m, dict)] if status == 200 else []
        model = next((m for m in served if m.get("id") == repo), {})
        info = remote.run("vllm_info", timeout=STEP_LIMIT)
        if not info.ok or self._tunnel_up(live) is None:
            return None
        version = _json(version_body).get("version") if version_status == 200 else None
        return {"model": model.get("id"), "max_model_len": model.get("max_model_len"), "version": version,
                "image_digest": info.fields.get("image_digest") or None}

    def _fail_at(self, live: _Live, n: int, f: _StepFail) -> None:
        """A serving outside its launch fails at step n (the reconnect's checks, a cut-off launch): retry() runs it
        again from there. The tunnel closes; on_failed fires."""
        steps = [dict(s) for s in live.steps]
        steps[n - 1] = {"n": n, "status": "fail", "seconds": None, "detail": f.detail}
        with self._lock:
            tunnel, live.tunnel = live.tunnel, None
        if tunnel is not None:
            tunnel.close()
        if self._save(live, status=f.status, step=n, steps=steps, reason=f.code, idle_since=None):
            self._fire("failed", live.endpoint_id, f.code)

    def _heartbeat(self, live: _Live, running: bool, settings: Optional[dict] = None) -> bool:
        """heartbeat <0|1> <hours|none> <idle|none> to the instance's watchdog; last_heartbeat_at when it arrived."""
        settings = settings or self.ctx.app.lambda_settings()
        hours, idle = settings["watchdog_hours"], settings["idle_minutes"]
        try:
            remote = self._remote(live)
        except (_StepFail, OSError):
            return False
        res = remote.run("heartbeat", ["1" if running else "0", "none" if hours is None else hours,
                                       "none" if idle is None else idle], timeout=STEP_LIMIT)
        with self._lock:
            live.beat_at, live.beat_ok = time.monotonic(), res.ok
            if res.ok:
                live.beat_running = running
        if res.ok:
            self._save(live, last_heartbeat_at=_iso(self.clock()), heartbeat_running=running)
        return res.ok

    def dismiss(self, notice_id: str) -> None:
        """The notice's 닫기. LookupError for one not shown."""
        with self._lock:
            kept = [n for n in self._notices if n["id"] != notice_id]
            if len(kept) == len(self._notices):
                raise LookupError("not_found")
            self._notices = kept

    def _add_notice(self, kind: str, *, row: Optional[dict] = None, instance: Optional[dict] = None, **fields) -> None:
        notice = {"id": None, "kind": kind, "serving_id": None, "instance_id": None, "instance_type": None, "gpu": None,
                  "price_cents_per_hour": None, "minutes_closed": None, "spent_closed_cents": None,
                  "spent_total_cents": None, "hours_limit": None}
        if row is not None:
            notice.update(serving_id=row["id"], instance_id=row["instance_id"], instance_type=row["instance_type"],
                          gpu=row["gpu"], price_cents_per_hour=row["price_cents_per_hour"])
        if instance is not None:
            notice.update(instance_id=instance.get("id"), instance_type=instance.get("instance_type"),
                          gpu=instance.get("gpu"), price_cents_per_hour=instance.get("price_cents_per_hour"))
        notice.update(fields)
        notice["id"] = "%s-%s" % (kind, notice["serving_id"] or notice["instance_id"])
        with self._lock:
            if all(n["id"] != notice["id"] for n in self._notices):
                self._notices.append(notice)

    # --- quit, sleep and settings ---------------------------------------------------------------------------------
    def quit_plan(self) -> dict:
        """What closing the app does (design §8.2): none (nothing bills), terminate (nothing in use, or the setting says
        so), or ask (in use, and the setting keeps it). It looks at what quit() would: everything _billing_lives()
        gives, a launch request still in flight included. The money and GPU are those of what would be kept when
        asking, else of everything billing."""
        settings = self.ctx.app.lambda_settings()
        rows = {r["id"]: r for r in self.ctx.app.servings(live=True)}
        pairs = [(live, rows[live.id]) for live in self._billing_lives() if live.id in rows]
        billed = [row for _, row in pairs]
        used = [row for live, row in pairs if not live.ending and self.in_use(live.endpoint_id)]
        if not billed:
            action, shown = "none", []
        elif used and settings["quit_with_runs"] == "keep":
            action, shown = "ask", used
        else:
            action, shown = "terminate", billed
        now = self.clock()
        return {"action": action, "gpu": shown[0]["gpu"] if shown else None, "count": len(shown),
                "cents_per_hour": sum(r["price_cents_per_hour"] for r in shown),
                "spent_cents": sum(cost_cents(r["price_cents_per_hour"], r["first_healthy"], now) for r in shown),
                "watchdog": bool(settings["watchdog"]), "watchdog_hours": settings["watchdog_hours"]}

    def bills_or_may(self) -> bool:
        """Whether an instance of this install bills, or may: a serving with an instance Lambda has not said is gone
        (one being ended too, until Lambda confirms), a launch request that may make one, a launch reserved whose row is
        not written yet, or an orphan notice. The Lambda key must not change meanwhile (server._guard_lambda_key):
        another account's key would answer not found for it, and the engine could no longer end it. Memory only: call
        it with no lock held."""
        if self._billing_lives():
            return True
        with self._lock:
            return (None in self._by_endpoint.values()
                    or any(n["kind"] == "orphan" for n in self._notices)
                    or any(live.instance_id and live.lambda_status not in _GONE_SEEN for live in self._live.values()))

    def _billing_lives(self) -> List[_Live]:
        """Live servings that bill or may: an instance, a launch request that may make one, or a terminate Lambda has
        not taken yet."""
        with self._lock:
            return [live for live in self._live.values()
                    if (live.instance_id and live.lambda_status not in _GONE_SEEN
                        or live.working and int(live.step or 1) <= 1)
                    and (not live.ending or live.terminate_pending and not live.terminating)]

    def _all_within(self, jobs: list, deadline: float) -> list:
        """Run each (fn, args) in its own thread; their results by the deadline (False for one still running)."""
        results: list = [False] * len(jobs)

        def run(i, fn, args):
            try:
                results[i] = fn(*args)
            except Exception:  # noqa: BLE001  a failure is a False
                traceback.print_exc(file=sys.stderr)
        threads = [threading.Thread(target=run, args=(i, fn, args), name="lambda-quit-%d" % i, daemon=True)
                   for i, (fn, args) in enumerate(jobs)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))
        return [results[i] if not t.is_alive() else False for i, t in enumerate(threads)]

    def quit(self, action: str) -> dict:
        """The app closes (design §8.2): what is not in use is terminated; what is in use is kept with "keep" (a last
        heartbeat says running) and terminated with "terminate". Within QUIT_WAIT; {"ok": False} when a terminate did
        not get through (it stays terminate_pending for the next start). ValueError bad_action."""
        if action not in ("keep", "terminate"):
            raise ValueError("bad_action")
        deadline = time.monotonic() + QUIT_WAIT
        settings = self.ctx.app.lambda_settings()
        ends, keeps = [], []
        for live in self._billing_lives():
            (keeps if action == "keep" and not live.ending and self.in_use(live.endpoint_id) else ends).append(live)
        jobs = [(self._terminate_by, (live, "quit", deadline)) for live in ends]
        jobs += [(self._heartbeat, (live, True, settings)) for live in keeps if live.watchdog and live.ip]
        results = self._all_within(jobs, deadline)
        return {"ok": all(results[:len(ends)])}

    def _terminate_by(self, live: _Live, reason: str, deadline: float) -> bool:
        return self.terminate(live.id, reason=reason, wait=max(0.0, deadline - time.monotonic()))

    def power(self, event: str) -> dict:
        """The laptop's power events (design §8.3). suspend: ready servings go lost (on_lost "paused"; no reconnect
        until the resume, or SLEEP_HOLD if the wake is never heard) and what is not in use is terminated. resume: pending terminates are sent first (F11), then
        lost servings reconnect. shutdown: quit() with the setting's action. ValueError bad_event."""
        if event == "suspend":
            return self._suspend()
        if event == "resume":
            return self._resume_all()
        if event == "shutdown":
            return self.quit(self.ctx.app.lambda_settings()["quit_with_runs"])
        raise ValueError("bad_event")

    def _suspend(self) -> dict:
        """What is not in use is terminated; what is kept (in use, design §8.1) gets a last heartbeat saying running,
        as quit("keep") gives it, so a sleep longer than the idle minutes never lets its watchdog end it (I6)."""
        deadline = time.monotonic() + QUIT_WAIT
        settings = self.ctx.app.lambda_settings()
        with self._lock:
            self._asleep_at = self.clock()
        idle, kept = [], []
        for live in self._billing_lives():
            (kept if self.in_use(live.endpoint_id) else idle).append(live)
        for live in self._lives():  # every ready one: its tunnel will not survive the sleep
            self._lose(live, reconnect=False)
        jobs = [(self._terminate_by, (live, "sleep", deadline)) for live in idle]
        jobs += [(self._heartbeat, (live, True, settings)) for live in kept
                 if not live.ending and live.watchdog and live.ip]
        results = self._all_within(jobs, deadline)
        return {"ok": all(results[:len(idle)])}

    def _resume_all(self) -> dict:
        deadline = time.monotonic() + QUIT_WAIT
        with self._lock:
            self._asleep_at = None
            lives = list(self._live.values())
            for live in lives:
                live.status_at = None  # the next tick asks Lambda about each at once
        pending = [live for live in lives if live.ending and live.terminate_pending and not live.terminating]
        results = self._all_within([(self._retry_terminate, (live, False)) for live in pending], deadline)
        for live in self._lives():
            if live.status == "lost":
                self._start_reconnect(live)
        return {"ok": all(results)}

    def set_settings(self, patch: dict) -> dict:
        """Save the Lambda settings (ValueError bad_setting) and return them. In a thread, live servings then follow:
        the watchdog is installed or removed, and a heartbeat carries the limit and the idle minutes at once."""
        settings = self.ctx.app.set_lambda_settings(patch)
        threading.Thread(target=self._apply_settings, name="lambda-settings", daemon=True).start()
        return settings

    def _apply_settings(self) -> None:
        with self._settings_lock:
            settings = self.ctx.app.lambda_settings()
            for live in self._lives():
                if self._stopped:
                    return
                try:
                    self._apply_to(live, settings, locked=True)
                except _Cancelled:
                    pass
                except Exception:  # noqa: BLE001  the next change, or reconnect, tries again
                    traceback.print_exc(file=sys.stderr)

    def _apply_to(self, live: _Live, settings: dict, *, beat: bool = True, locked: bool = False) -> None:
        """Make one serving's watchdog match the settings: installed with the Lambda key on stdin, or removed, then
        (with beat) a heartbeat. Only a serving past step 4 that ssh can reach; one before step 4 reads the setting
        there."""
        if not locked:
            with self._settings_lock:
                return self._apply_to(live, settings, beat=beat, locked=True)
        with self._lock:
            past_prepare = live.steps[3]["status"] == "done"
            reachable = not live.ending and live.status not in ("lost", "unknown", "stalled", "terminating")
            usable = past_prepare and reachable and bool(live.ip and live.host_key)
            on = live.watchdog
        if not usable:
            return
        if settings["watchdog"] and not on:
            key = self.ctx.secrets.get("lambda")
            if not key:
                return
            res = self._remote(live).run("watchdog_install", [live.instance_id, lambda_api.base_url()],
                                         stdin_lines=[key], timeout=STEP_LIMIT)
            if not res.ok or not self._save(live, watchdog=True):
                return
        elif not settings["watchdog"] and on:
            if self._remote(live).run("watchdog_remove", timeout=STEP_LIMIT).ok:
                self._save(live, watchdog=False)
            return
        if beat and live.watchdog:
            self._heartbeat(live, self.in_use(live.endpoint_id), settings)

    # --- status and the view ----------------------------------------------------------------------------------------
    def status(self) -> dict:
        """The GET /v1/lambda payload, from the rows and what the monitor last saw: no Lambda call, no ssh (F28)."""
        settings = self.ctx.app.lambda_settings()
        views = [self.view(r) for r in self.ctx.app.servings(live=True)]
        billed = [v for v in views if v["billable"]]
        billing = None
        if billed:
            ends = sorted(v["idle_ends_at"] for v in billed if v["idle_ends_at"])
            billing = {"count": len(billed), "cents_per_hour": sum(v["price_cents_per_hour"] for v in billed),
                       "spent_cents": sum(v["spent_cents"] for v in billed), "gpu": billed[0]["gpu"],
                       "idle_ends_at": ends[0] if ends else None,
                       "kept_for_paused": any(v["kept_for_paused"] for v in billed),
                       "unknown": any(v["state"] == "unknown" for v in billed)}
        with self._lock:
            notices = [dict(n) for n in self._notices]
        return {"key": bool(self.ctx.secrets.get("lambda")), "hf_token": bool(self.ctx.secrets.get("huggingface")),
                "lambda": self._lambda_state(), "api": lambda_api.base_url(), "ssh": lambda_ssh.ssh_path(),
                "ssh_fingerprint": self._ssh_fingerprint(), "settings": settings, "servings": views,
                "billing": billing, "notices": notices}

    def _ssh_fingerprint(self) -> Optional[str]:
        """The app key's fingerprint, read once per key (ssh-keygen runs locally); None before the first launch."""
        try:
            with open(os.path.join(self.ctx.data_dir, "lambda", "ssh", "id_ed25519.pub"), encoding="utf-8") as f:
                public = f.read().strip()
        except OSError:
            return None
        with self._lock:
            if self._fingerprint[0] == public:
                return self._fingerprint[1]
        fingerprint = lambda_ssh.fingerprint(self.ctx.data_dir)
        with self._lock:
            self._fingerprint = (public, fingerprint)
        return fingerprint

    def view(self, serving: dict) -> dict:
        """The ServingView of a serving row: never its IP, its host key or a key."""
        s = serving
        steps = s["steps"]
        config = self.ctx.app.lambda_endpoint(s["endpoint_id"]) or {}
        download = steps[4] if len(steps) > 4 and steps[4]["status"] != "wait" else None
        download = (download or {}).get("detail") or {}
        failed = next((st for st in steps if st["status"] == "fail"), None)
        billable = _billable(s)
        in_use, paused_only = self._usage(s["endpoint_id"])
        return {
            "id": s["id"], "endpoint_id": s["endpoint_id"], "repo": config.get("repo"),
            "instance_type": s["instance_type"], "gpu": s["gpu"], "gpus": s["gpus"], "region": s["region"],
            "price_cents_per_hour": s["price_cents_per_hour"],
            "state": s["status"], "step": s["step"], "steps": steps, "reason": s["reason"],
            "billable": billable,
            "spent_cents": cost_cents(s["price_cents_per_hour"], s["first_healthy"], s["ended_at"] or self.clock()),
            "first_healthy": s["first_healthy"],
            "idle_ends_at": self._idle_ends_at(s),
            "kept_for_paused": billable and paused_only,
            "in_use": in_use,
            "probe_id": s["probe_id"],
            "download": {"bytes": download.get("bytes"), "total": download.get("total")} if "total" in download else None,
            "log_tail": ((failed or {}).get("detail") or {}).get("log_tail"),
        }

    def _idle_ends_at(self, s: dict) -> Optional[str]:
        if not s["idle_since"] or s["status"] not in IDLE_STATES:
            return None
        minutes = self.ctx.app.lambda_settings()["idle_minutes"]
        start = _epoch(s["idle_since"])
        return None if minutes is None or start is None else _iso(start + minutes * 60)

    # --- the worker -----------------------------------------------------------------------------------------------
    def _save(self, live: _Live, **fields) -> bool:
        """Write fields to the serving's row and its memory; False, writing nothing, once the serving is ending or the
        engine is stopping."""
        with self._cond:
            if live.ending or self._stopped:
                return False
            live.busy += 1
            for name in _MIRROR:
                if name in fields:
                    setattr(live, name, fields[name])
        try:
            self.ctx.app.update_serving(live.id, **fields)
        finally:
            with self._cond:
                live.busy -= 1
                self._cond.notify_all()
        return True

    def _put(self, live: _Live, **fields) -> None:
        if not self._save(live, **fields):
            raise _Cancelled()

    def _work(self, live: _Live, first: int) -> None:
        try:
            self._beat_while_working(live, now=True)  # a retry or a resume: the last heartbeat may have said 0 (I6)
            self._run_steps(live, first)
        except _Cancelled:
            pass
        except Exception as e:  # noqa: BLE001  a bug must not leave the serving looking busy forever
            traceback.print_exc(file=sys.stderr)
            try:  # best effort: the serving fails at its step, so retry() and terminate() can reach it
                n = min(max(int(live.step or first), 1), len(STEP_NAMES))
                self._fail(live, n, self.clock(), _StepFail("error", {"error": type(e).__name__}))
            except Exception:  # noqa: BLE001
                traceback.print_exc(file=sys.stderr)
        finally:
            with self._lock:
                live.working = False

    def _run_steps(self, live: _Live, first: int) -> None:
        for n in range(first, len(STEP_NAMES) + 1):
            if live.cancel.is_set():
                raise _Cancelled()
            started = self.clock()
            steps = [dict(s) for s in live.steps]
            steps[n - 1] = {"n": n, "status": "run", "seconds": None, "detail": None}
            self._put(live, status=STEP_STATUS[n - 1], step=n, steps=steps, reason=None)
            try:
                detail = getattr(self, "_step_" + STEP_NAMES[n - 1])(live)
            except _StepFail as f:
                self._fail(live, n, started, f)
                return
            except _Cancelled:
                raise
            except Exception as e:  # noqa: BLE001  reported as the step's failure; the type is enough to find it
                if live.cancel.is_set():
                    raise _Cancelled()
                traceback.print_exc(file=sys.stderr)
                self._fail(live, n, started, _StepFail("error", {"error": type(e).__name__}))
                return
            steps = [dict(s) for s in live.steps]
            steps[n - 1] = {"n": n, "status": "done", "seconds": round(self.clock() - started, 1), "detail": detail}
            if n < len(STEP_NAMES):
                self._put(live, steps=steps)
            else:  # one write: the row says ready exactly when step 7 is done
                self._put(live, steps=steps, status="ready")
        self._fire("ready", live.endpoint_id)

    def _beat_while_working(self, live: _Live, now: bool = False) -> None:
        """While the manager works on a serving whose instance has the watchdog (a retry, a resume, a long download or
        wait for vLLM), the watchdog hears "1" at once with `now`, else every HEARTBEAT_EVERY: its idle rule or its hour
        limit must not end the instance under the work (I6). What the heartbeat answers is not waited for beyond its
        ssh call; a missed one is tried again at the next interval."""
        with self._lock:
            due = bool(live.watchdog and live.ip) and (now or live.beat_at is None
                                                       or time.monotonic() - live.beat_at >= HEARTBEAT_EVERY)
        if due:
            self._heartbeat(live, True)

    def _fail(self, live: _Live, n: int, started: float, f: _StepFail) -> None:
        if live.cancel.is_set():
            return  # ending or shutting down: nothing to report
        steps = [dict(s) for s in live.steps]
        steps[n - 1] = {"n": n, "status": "fail", "seconds": round(self.clock() - started, 1), "detail": f.detail}
        if self._save(live, status=f.status, reason=f.code, steps=steps):
            self._fire("failed", live.endpoint_id, f.code)

    def _clean(self, live: _Live, text: str, limit: int) -> str:
        """Remote text as it may be stored: known keys, the IP and key-shaped strings masked, the last limit chars."""
        hide = self._secret_values(live.endpoint_id) + ([live.ip] if live.ip else [])
        text = mask_keys(lambda_ssh.redact(text or "", hide), None, None)
        return text[-limit:].strip()

    def _error_detail(self, live: _Live, res) -> Optional[dict]:
        text = self._clean(live, res.err or res.out, ERROR_LIMIT)
        return {"error": text} if text else None

    # --- ssh helpers ----------------------------------------------------------------------------------------------
    def _known_hosts(self, serving_id: str) -> str:
        return os.path.join(self.ctx.data_dir, "lambda", "known_hosts", serving_id)

    def _remote(self, live: _Live) -> Remote:
        """ssh to the serving's instance with its pinned host key (the known_hosts line is written first)."""
        if live.ending:
            raise _Cancelled()
        path = self._known_hosts(live.id)
        lambda_ssh.write_known_hosts(path, live.ip, live.host_key)
        endpoint_id = live.endpoint_id
        try:
            return Remote(live.ip, self._ssh_key()["path"], path, lambda: self._secret_values(endpoint_id),
                          children=self._children)
        except SshError as e:
            raise _StepFail(e.code)

    def _previous_port(self, live: _Live) -> Optional[int]:
        """The port this endpoint's last serving used, so its URL stays the same when it is free."""
        ports = [s["local_port"] for s in self.ctx.app.servings(live.endpoint_id) if s["local_port"] and s["id"] != live.id]
        return ports[-1] if ports else None

    def _open_tunnel(self, live: _Live, remote: Remote) -> None:
        try:
            port = lambda_ssh.free_port(live.local_port or self._previous_port(live))
            tunnel = remote.tunnel(port)
        except SshError as e:
            raise _StepFail(e.code)
        with self._lock:
            cancelled = live.cancel.is_set()
            old = None
            if not cancelled:
                old, live.tunnel = live.tunnel, tunnel
        if cancelled:
            tunnel.close()
            raise _Cancelled()
        if old is not None:
            old.close()
        self._put(live, local_port=port)

    def _ensure_tunnel(self, live: _Live, remote: Remote) -> None:
        with self._lock:
            tunnel = live.tunnel
        if tunnel is None or not tunnel.alive():
            self._open_tunnel(live, remote)

    # --- the seven steps --------------------------------------------------------------------------------------
    def _step_launch(self, live: _Live) -> dict:
        client = self._client()
        config = self.ctx.app.lambda_endpoint(live.endpoint_id)
        install = lambda_ssh.install_id(self.ctx.data_dir)
        key_name = "klassify-" + install
        try:
            client.ensure_ssh_key(key_name, self._ssh_key()["public"])
        except LambdaError as e:
            raise _StepFail(e.code)
        try:
            host_private, host_public = lambda_ssh.new_host_key()
        except (SshError, OSError):
            raise _StepFail("ssh_failed")
        user_data = lambda_ssh.user_data(host_private, host_public)
        host_private = None  # the instance gets the private half once, in user_data; the app keeps the public half
        tags = {"klassify-install": install, "klassify-serving": live.id}
        name = "klassify-" + config["repo"].split("/")[-1][:55]
        with self._cond:
            if live.cancel.is_set():
                raise _Cancelled()
            live.busy += 1  # terminate() waits for this request: an instance it makes is never missed
        try:
            try:
                instance_id = client.launch(region=live.region, instance_type=live.instance_type, ssh_key_name=key_name,
                                            name=name, tags=tags, user_data=user_data, image_family=IMAGE_FAMILY)
            except LambdaError as e:
                raise _StepFail(e.code)
            finally:
                user_data = None
            launched_at = _iso(self.clock())
            with self._lock:
                live.instance_id, live.host_key, live.launched_at = instance_id, host_public, launched_at
            # straight to the row, even when ending or stopping: whoever terminates it must know this instance
            self.ctx.app.update_serving(live.id, instance_id=instance_id, host_key=host_public, launched_at=launched_at,
                                        image_family=IMAGE_FAMILY)
        finally:
            with self._cond:
                live.busy -= 1
                self._cond.notify_all()
        return {"instance_id": instance_id}

    def _step_boot(self, live: _Live) -> dict:
        client = self._client()
        start = self.clock()  # BOOT_LIMIT from this step's own start: a retry or a resume gets the whole wait
        seen = None
        while True:
            try:
                inst = client.instance(live.instance_id)
            except LambdaError as e:
                if e.code == "key_rejected":
                    raise _StepFail(e.code)
                inst = {}  # unreachable or busy for now: ask again
            if inst is None:
                self._put(live, lambda_status="not_found")  # no longer billable
                raise _StepFail("gone")
            status = inst.get("status")
            if status == "active" and inst.get("ip"):
                first = _epoch(inst.get("first_healthy"))
                self._put(live, ip=inst["ip"], lambda_status=status,
                          first_healthy=_iso(first if first is not None else self.clock()))
                return {"lambda_status": status}
            if status in GONE:
                self._put(live, lambda_status=status)
                raise _StepFail("gone")
            if status and status != seen:
                seen = status
                self._put(live, lambda_status=status)
            if self.clock() - start >= BOOT_LIMIT:
                raise _StepFail("stalled", {"lambda_status": status}, status="stalled")
            if live.cancel.wait(self.boot_poll):
                raise _Cancelled()

    def _step_ssh(self, live: _Live) -> dict:
        remote = self._remote(live)
        start = self.clock()
        while True:
            try:
                remote.upload_script()  # first: the gpu step runs the helper this puts there
                res = remote.run("gpu", timeout=STEP_LIMIT)
                if res.ok and _driver_major(res.fields.get("driver")) is not None:
                    break
                code = {"host_key_mismatch": "host_key_mismatch", 255: "unreachable"}.get(res.code, "ssh_failed")
            except SshError as e:
                code = e.code
            if code == "host_key_mismatch":
                raise _StepFail(code)
            if self.clock() - start >= SSH_WAIT:
                raise _StepFail(code)
            if live.cancel.wait(self.boot_poll):  # sshd may not be up yet right after `active`
                raise _Cancelled()
        driver = res.fields["driver"]
        major = _driver_major(driver)
        gpus = _int(res.fields.get("gpus")) or live.gpus
        detail = {"driver": driver, "gpus": gpus, "gpu_name": res.fields.get("gpu_name"),
                  "gpu_mem_mib": _int(res.fields.get("gpu_mem_mib")), "compat": major < DRIVER_COMPAT}
        if major < DRIVER_MIN:
            raise _StepFail("driver_too_old", detail)
        self._put(live, driver=driver, gpus=gpus, compat=major < DRIVER_COMPAT)
        self._open_tunnel(live, remote)
        return detail

    def _step_prepare(self, live: _Live) -> dict:
        remote = self._remote(live)
        res = remote.run("pull", [IMAGE], timeout=PULL_LIMIT)
        if not res.ok:
            raise _StepFail("pull_failed", self._error_detail(live, res))
        detail = {"image_id": res.fields.get("image_id"), "watchdog": False}
        settings = self.ctx.app.lambda_settings()
        if settings["watchdog"]:
            key = self.ctx.secrets.get("lambda")
            if not key:
                raise _StepFail("lambda_key_missing")
            res = remote.run("watchdog_install", [live.instance_id, lambda_api.base_url()], stdin_lines=[key],
                             timeout=STEP_LIMIT)
            if not res.ok:
                raise _StepFail("watchdog_failed", self._error_detail(live, res))
            self._put(live, watchdog=True)
            detail["watchdog"] = True
            # the first real heartbeat, right away: the helper's placeholder says nothing of this user's settings.
            # If it does not arrive, the step says so and the monitor's heartbeats take over once the serving is ready.
            hours, idle = settings["watchdog_hours"], settings["idle_minutes"]
            res = remote.run("heartbeat", ["1", "none" if hours is None else hours, "none" if idle is None else idle],
                             timeout=STEP_LIMIT)
            detail["heartbeat"] = res.ok
            if res.ok:
                with self._lock:
                    live.beat_at, live.beat_ok, live.beat_running = time.monotonic(), True, True
                self._put(live, last_heartbeat_at=_iso(self.clock()), heartbeat_running=True)
        return detail

    def _step_download(self, live: _Live) -> dict:
        remote = self._remote(live)
        config = self.ctx.app.lambda_endpoint(live.endpoint_id)
        token = ""
        if config["token_needed"]:  # pre-flight F30: from the endpoint row, which a relaunch after a restart has too
            token = self.ctx.secrets.get("huggingface") or ""
            if not token:
                raise _StepFail("hf_token_missing")
        total = int(config["download_bytes"] or 0)
        args = [IMAGE, config["repo"], config["revision"]] + list(DOWNLOAD_EXCLUDE)
        box: dict = {}
        done = threading.Event()

        def download(stdin_lines):
            try:
                box["res"] = remote.run("download", args, stdin_lines=stdin_lines, timeout=DOWNLOAD_LIMIT)
            except BaseException as e:  # noqa: BLE001  handed to the worker below
                box["error"] = e
            finally:
                done.set()

        threading.Thread(target=download, args=([token],), name="lambda-download-" + live.id, daemon=True).start()
        token = ""
        detail = {"bytes": 0, "total": total, "token_sent": bool(config["token_needed"])}
        next_poll = time.monotonic() + self.progress_every
        while not done.wait(0.1):
            if live.cancel.is_set():
                raise _Cancelled()
            self._beat_while_working(live)
            if time.monotonic() >= next_poll:
                got = remote.run("progress", timeout=STEP_LIMIT)
                received = _int(got.fields.get("bytes")) if got.ok else None
                if received is not None:
                    detail["bytes"] = received
                    steps = [dict(s) for s in live.steps]
                    steps[4] = dict(steps[4], detail=dict(detail))
                    self._put(live, steps=steps)
                next_poll = time.monotonic() + self.progress_every
        if "error" in box:
            raise box["error"]
        res = box["res"]
        weights = _int(res.fields.get("weights"))  # the helper fails a download that left no .safetensors (L5)
        if weights is not None:
            detail["weights"] = weights
        if res.fields.get("token_left") == "1":
            raise _StepFail("token_left", dict(detail, token_cleared=False))
        if not res.ok:
            raise _StepFail("download_failed", dict(detail, **(self._error_detail(live, res) or {})))
        detail.update(bytes=total, token_cleared=res.fields.get("token_cleared") == "1")
        return detail

    def _vllm_failure(self, live: _Live, remote: Remote, res=None, **extra) -> _StepFail:
        """vllm_failed with the container log's tail (redacted) and, for a start that failed, its error."""
        log = remote.run("vllm_log", timeout=STEP_LIMIT)
        detail = dict(extra)
        detail["log_tail"] = self._clean(live, log.out or log.err, LOG_LIMIT) or None
        if res is not None:
            detail.update(self._error_detail(live, res) or {})
        return _StepFail("vllm_failed", detail)

    def _crashed(self, live: _Live, remote: Remote) -> Optional[_StepFail]:
        """A look at the vLLM container while /health does not answer yet (L2, R-P4-22): vllm_failed, with its restarts,
        its state and its log's tail, when it has restarted CRASH_RESTARTS times or is neither running nor restarting
        (stopped, or gone): it would only crash-loop until HEALTH_LIMIT, 20 paid minutes, as a CUDA the driver cannot
        run does. None while it may still come up, or when vllm_info did not answer (or names neither)."""
        info = remote.run("vllm_info", timeout=STEP_LIMIT)
        if not info.ok:
            return None
        restarts, state = _int(info.fields.get("restarts")), info.fields.get("state")
        if state is not None:
            state = state if re.fullmatch(r"[a-z]{1,20}", state) else "other"
        if (restarts is not None and restarts >= CRASH_RESTARTS) or state not in (None, "running", "restarting"):
            return self._vllm_failure(live, remote, restarts=restarts, state=state)
        return None

    def _step_vllm(self, live: _Live) -> dict:
        remote = self._remote(live)
        config = self.ctx.app.lambda_endpoint(live.endpoint_id)
        key = self.ctx.secrets.get("endpoint:" + live.endpoint_id)
        if not key:
            raise _StepFail("vllm_key_missing")
        args = [IMAGE, config["repo"], config["revision"], config["dtype"], config["max_model_len"], live.gpus or 1,
                config["tool_call_parser"] or "-", config["reasoning_parser"] or "-", 1 if live.compat else 0]
        res = remote.run("vllm_start", args, stdin_lines=[key], timeout=STEP_LIMIT * 3)
        if not res.ok:
            raise self._vllm_failure(live, remote, res)
        start = looked = self.clock()
        while True:
            self._ensure_tunnel(live, remote)
            base = "http://127.0.0.1:%d" % live.local_port
            if _get(base + "/health", key)[0] == 200:
                break
            now = self.clock()
            if now - start >= HEALTH_LIMIT:
                raise self._vllm_failure(live, remote)
            if now - looked >= CRASH_EVERY:
                looked = now
                crashed = self._crashed(live, remote)
                if crashed is not None:
                    raise crashed
            self._beat_while_working(live)
            if live.cancel.wait(self.boot_poll):
                raise _Cancelled()
        served = [m for m in _get_json(base + "/v1/models", key).get("data") or [] if isinstance(m, dict)]
        model = next((m for m in served if m.get("id") == config["repo"]), None)
        if model is None:
            raise self._vllm_failure(live, remote, served=[str(m.get("id"))[:200] for m in served])
        version = _get_json(base + "/version", key).get("version")
        info = remote.run("vllm_info", timeout=STEP_LIMIT)
        return {"model": model["id"], "max_model_len": model.get("max_model_len"), "version": version,
                "image_digest": info.fields.get("image_digest") or None}

    def _step_check(self, live: _Live) -> dict:
        self._ensure_tunnel(live, self._remote(live))
        if live.purpose == "batch":
            return self._quick_check(live)
        with self._lock:  # the probe finds the tunnel through current(): ready in memory first, in the row with step 7
            if live.cancel.is_set():
                raise _Cancelled()
            live.status = "ready"
        try:
            probe = self.ctx.probes.start(live.endpoint_id)
        except LookupError:
            raise _StepFail("probe_failed")
        self._put(live, probe_id=probe["id"])
        return {"probe_id": probe["id"]}

    def _quick_check(self, live: _Live) -> dict:
        """probe-1 checks 1-3 against the tunnel (no probe row): they must not fail where the last full probe passed."""
        endpoint = self.ctx.app.endpoint(live.endpoint_id)
        config = self.ctx.app.lambda_endpoint(live.endpoint_id)
        key = self.ctx.secrets.get("endpoint:" + live.endpoint_id)
        if not key:
            raise _StepFail("vllm_key_missing")
        target = dict(endpoint, base_url="http://127.0.0.1:%d/v1" % live.local_port)
        quick = run_probe(lambda timeout: provider_for(target, key, None, timeout=timeout), self.ctx.probes.env(),
                          context_length=config["max_model_len"], quick=True)
        last = self.ctx.app.latest_probe(live.endpoint_id, status="done")
        full = (last or {}).get("result")
        regressions = quick_regressions(quick, full if full and not full.get("quick") else None)
        detail = {"quick": {"ok": quick["ok"], "median_seconds": quick.get("median_seconds"),
                            "checks": [{"n": c["n"], "status": c["status"], "kind": c["kind"], "code": c["code"]}
                                       for c in quick["checks"] if c["n"] <= 3]},
                  "regressions": regressions}
        if regressions:
            raise _StepFail("probe_failed", detail)
        return detail
