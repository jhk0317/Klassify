"""The Lambda manager: it launches a serving of a Lambda endpoint in seven steps, retries a failed step, ends a serving on
request, and gives each endpoint's tunnel URL while its serving is ready.

A serving is one instance's life. launch() reserves the endpoint, writes the serving row and starts one worker thread for
the steps:
  1 launch    register the app's ssh key, make a host key, launch the instance with only the public half kept
  2 boot      poll the instance until it is active (BOOT_LIMIT: then the serving is stalled)
  3 ssh       pin the host key in known_hosts, upload the helper, read the GPU and driver, open the tunnel
  4 prepare   pull the vLLM image by digest; with the watchdog setting on, install it and send a first heartbeat
  5 download  the weights, the HF token on stdin only for a repository that needs one, then checked gone
  6 vllm      start vLLM with its key on stdin, wait for /health, read what it serves
  7 check     a connect launch: the full probe-1 through ProbeJobs, started once the serving is ready; a batch's
              relaunch: probe-1 checks 1-3, which must not fail where the endpoint's last full probe passed
Every step bills, so a failed step leaves the instance on (status failed) for retry() from that step or terminate().

Locks (pre-flight F5): self._lock guards the in-memory state and nothing else. It is never held while calling the app
store, a callback, Lambda or ssh: state is reserved in memory under it and rows are written after. A worker counts its
row writes (and the launch request) in `busy`, so terminate() can wait for one in flight before it writes `ended`; once
a serving is ending, its worker writes nothing more.

Keys: the Lambda key goes to LambdaClient (an Authorization header) and to watchdog_install's stdin, the HF token and
the vLLM key to ssh stdin only. Remote output is redacted with every key the engine knows, the instance IP and anything
shaped like an API key before it is stored. A view never carries the IP, the host key or a key.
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
from typing import Dict, List, Optional, Tuple

from . import lambda_api, lambda_ssh
from .agentdojo_sched import redact as mask_keys
from .endpoints import is_lambda, provider_for
from .hf_check import DOWNLOAD_EXCLUDE
from .lambda_api import LambdaClient, LambdaError
from .lambda_ssh import Remote, SshError
from .probe import quick_regressions, run_probe

VLLM_VERSION = "0.35.0"
IMAGE = "vllm/vllm-openai@sha256:626d4b152473e627bf5e90e91e4e37a654e9e3701c27926e89acec55a6cc3c56"
IMAGE_FAMILY = "lambda-stack-24-04"
STEP_NAMES = ("launch", "boot", "ssh", "prepare", "download", "vllm", "check")
STEP_STATUS = ("launching", "booting", "connecting", "preparing", "downloading", "starting", "checking")
BOOT_POLL = 10.0
BOOT_LIMIT = 900.0
SSH_WAIT = 180.0
HEALTH_LIMIT = 1200.0
DRIVER_COMPAT = 580
DRIVER_MIN = 535
PROGRESS_EVERY = 10.0
PURPOSES = ("connect", "batch")
GONE = ("terminated", "terminating", "preempted")
PULL_LIMIT = 3600.0
DOWNLOAD_LIMIT = 6 * 3600.0
STEP_LIMIT = 120.0  # any other remote step
HTTP_TIMEOUT = 5.0
JOIN_WAIT = 5.0
LOG_LIMIT = 4000
ERROR_LIMIT = 300
# what the manager mirrors in memory from a serving's row
_MIRROR = ("status", "step", "steps", "instance_id", "ip", "host_key", "local_port", "gpus", "compat", "launched_at",
           "watchdog")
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


def cost_cents(price_cents_per_hour: int, first_healthy: Optional[str], until: str) -> float:
    """What a serving cost from first_healthy to until: whole minutes, rounded up; 0.0 before first_healthy."""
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


def _get_json(url: str, key: str) -> dict:
    status, body = _get(url, key)
    if status != 200:
        return {}
    try:
        data = json.loads(body.decode("utf-8"))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


class _StepFail(Exception):
    """A step that failed: the serving becomes `status` (failed, or stalled) with reason `code`."""

    def __init__(self, code: str, detail: Optional[dict] = None, status: str = "failed"):
        super().__init__(code)
        self.code, self.detail, self.status = code, detail, status


class _Cancelled(Exception):
    """The serving is ending, or the engine is shutting down: the worker stops where it is."""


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
        self.thread = None
        self.cancel = threading.Event()  # stop working: terminate() and stop() set it
        self.ending = False  # terminate() owns the row from now on: the worker writes nothing more
        self.working = False  # a worker runs, or is about to
        self.busy = 0  # row writes, or the launch request, in flight


class LambdaManager:
    def __init__(self, ctx, *, interval: float = 5.0, boot_poll: float = BOOT_POLL, clock=time.time):
        self.ctx = ctx
        self.interval = interval
        self.boot_poll = boot_poll
        self.progress_every = PROGRESS_EVERY
        self.clock = clock
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._live: Dict[str, _Live] = {}
        self._by_endpoint: Dict[str, Optional[str]] = {}  # endpoint id -> its live serving (None: one is being made)
        self._callbacks: Dict[str, list] = {"ready": [], "lost": [], "failed": []}
        self._client_key: Optional[str] = None
        self._client_obj: Optional[LambdaClient] = None
        self._stopped = False
        for row in ctx.app.servings(live=True):  # the rows only: no network until something asks
            live = _Live(row)
            self._live[live.id] = live
            self._by_endpoint.setdefault(live.endpoint_id, live.id)

    # --- callbacks --------------------------------------------------------------------------------------------
    def on_ready(self, cb):
        """cb(endpoint_id) when a serving becomes ready."""
        self._add("ready", cb)

    def on_lost(self, cb):
        """cb(endpoint_id, code), code "paused" or "gone" (the monitor's, Task 9)."""
        self._add("lost", cb)

    def on_failed(self, cb):
        """cb(endpoint_id, reason) when a launch step fails or the boot stalls."""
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

    def _client(self) -> LambdaClient:
        """One client per Lambda key, so its pacing covers every thread; _StepFail without a key."""
        key = self.ctx.secrets.get("lambda")
        if not key:
            raise _StepFail("lambda_key_missing")
        with self._lock:
            if self._client_obj is None or self._client_key != key:
                self._client_key, self._client_obj = key, LambdaClient(key)
            return self._client_obj

    def _ssh_key(self) -> dict:
        try:
            return lambda_ssh.ensure_key(self.ctx.data_dir)
        except (SshError, OSError, ValueError):
            raise _StepFail("ssh_failed")

    # --- what the routes call ---------------------------------------------------------------------------------
    def launch(self, endpoint_id: str, *, instance_type: str, region: str, purpose: str = "connect") -> dict:
        """Start a serving of a Lambda endpoint; returns its view. LookupError for an unknown endpoint; ValueError
        not_lambda, lambda_key_missing, vllm_key_missing, hf_token_missing, serving_live, bad_instance_type, or a
        Lambda error code from reading the instance types."""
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
        except BaseException:
            with self._lock:  # nothing started: the endpoint is free again, or its failed serving is back as it was
                if self._by_endpoint.get(endpoint_id, "") is None:
                    if replaced is not None:
                        replaced.ending = False
                        self._live[replaced.id] = replaced
                        self._by_endpoint[endpoint_id] = replaced.id
                    else:
                        del self._by_endpoint[endpoint_id]
            raise
        live = _Live(row)
        with self._lock:
            self._live[live.id] = live
            self._by_endpoint[endpoint_id] = live.id
            self._start_locked(live, 1)
        return self.view(row)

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
        live; ValueError not_failed, lambda_key_missing or vllm_key_missing."""
        with self._lock:
            live = self._live.get(serving_id)
        if live is None:
            raise LookupError("not_found")
        if not self.ctx.secrets.get("lambda"):
            raise ValueError("lambda_key_missing")
        if not self.ctx.secrets.get("endpoint:" + live.endpoint_id):
            raise ValueError("vllm_key_missing")
        with self._lock:
            if live.status != "failed" or live.working or live.ending or self._stopped:
                raise ValueError("not_failed")
            live.working = True  # no second retry from here on
            first = min(max(int(live.step or 1), 1), len(STEP_NAMES))
        saved = False
        try:
            steps = [dict(s) for s in live.steps]
            steps[first - 1] = {"n": first, "status": "run", "seconds": None, "detail": None}
            saved = self._save(live, status=STEP_STATUS[first - 1], step=first, steps=steps, reason=None)
        finally:
            if not saved:  # it began ending meanwhile, or the write failed
                with self._lock:
                    live.working = False
        if not saved:
            raise ValueError("not_failed")
        with self._lock:
            self._start_locked(live, first)
        return self.view(self.ctx.app.serving(serving_id))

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
        """The user's 중단: the worker stops and the instance is terminated, end_reason "stopped"."""
        return self.terminate(serving_id, reason="stopped")

    def terminate(self, serving_id: str, *, reason: str) -> bool:
        """End a serving: stop its worker, close its tunnel, terminate its instance through Lambda, mark it ended with
        end_reason and remove its known_hosts. False when Lambda could not be told (the serving stays terminating,
        with terminate_pending, for a later try). LookupError for an unknown serving."""
        with self._cond:
            live = self._live.get(serving_id)
            if live is not None:
                live.ending = True
                live.cancel.set()
                while live.busy:  # a row write, or the launch request, in flight: after it, instance_id is known
                    self._cond.wait()
                tunnel, live.tunnel = live.tunnel, None
                instance_id, endpoint_id = live.instance_id, live.endpoint_id
        if live is None:
            row = self.ctx.app.serving(serving_id)
            if row is None:
                raise LookupError("not_found")
            if row["status"] == "ended":
                return True
            tunnel, instance_id, endpoint_id = None, row["instance_id"], row["endpoint_id"]
        if tunnel is not None:
            tunnel.close()
        self.ctx.app.update_serving(serving_id, status="terminating")
        if instance_id:
            try:
                self._client().terminate([instance_id])
            except (LambdaError, _StepFail) as e:
                if getattr(e, "code", None) != "not_found":  # not found: already gone, which is what we want
                    self.ctx.app.update_serving(serving_id, terminate_pending=True)
                    return False
        self.ctx.app.update_serving(serving_id, status="ended", ended_at=_iso(self.clock()), end_reason=reason,
                                    terminate_pending=False)
        try:
            os.remove(self._known_hosts(serving_id))
        except OSError:
            pass
        with self._lock:
            self._live.pop(serving_id, None)
            if self._by_endpoint.get(endpoint_id) == serving_id:
                del self._by_endpoint[endpoint_id]
        return True

    def stop(self) -> None:
        """The engine's shutdown: workers stop where they are, tunnels close. Nothing is terminated."""
        with self._lock:
            self._stopped = True
            lives = list(self._live.values())
            for live in lives:
                live.cancel.set()
        deadline = time.monotonic() + JOIN_WAIT
        for live in lives:
            thread = live.thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(max(0.0, deadline - time.monotonic()))
        for live in lives:
            with self._lock:
                tunnel, live.tunnel = live.tunnel, None
            if tunnel is not None:
                tunnel.close()

    # --- the view -----------------------------------------------------------------------------------------------
    def view(self, serving: dict) -> dict:
        """The ServingView of a serving row: never its IP, its host key or a key."""
        s = serving
        steps = s["steps"]
        config = self.ctx.app.lambda_endpoint(s["endpoint_id"]) or {}
        download = steps[4] if len(steps) > 4 and steps[4]["status"] != "wait" else None
        download = (download or {}).get("detail") or {}
        failed = next((st for st in steps if st["status"] == "fail"), None)
        return {
            "id": s["id"], "endpoint_id": s["endpoint_id"], "repo": config.get("repo"),
            "instance_type": s["instance_type"], "gpu": s["gpu"], "gpus": s["gpus"], "region": s["region"],
            "price_cents_per_hour": s["price_cents_per_hour"],
            "state": s["status"], "step": s["step"], "steps": steps, "reason": s["reason"],
            "billable": bool(s["instance_id"]) and s["status"] != "ended",
            "spent_cents": cost_cents(s["price_cents_per_hour"], s["first_healthy"], s["ended_at"] or _iso(self.clock())),
            "first_healthy": s["first_healthy"],
            "idle_ends_at": self._idle_ends_at(s),
            "kept_for_paused": False,
            "in_use": self.ctx.app.probe_active(s["endpoint_id"]),
            "probe_id": s["probe_id"],
            "download": {"bytes": download.get("bytes"), "total": download.get("total")} if "total" in download else None,
            "log_tail": ((failed or {}).get("detail") or {}).get("log_tail"),
        }

    def _idle_ends_at(self, s: dict) -> Optional[str]:
        if not s["idle_since"] or s["status"] not in ("ready", "failed", "stalled"):
            return None
        minutes = self.ctx.app.lambda_settings()["idle_minutes"]
        start = _epoch(s["idle_since"])
        return None if minutes is None or start is None else _iso(start + minutes * 60)

    # --- the worker -----------------------------------------------------------------------------------------------
    def _save(self, live: _Live, **fields) -> bool:
        """Write fields to the serving's row and its memory; False, writing nothing, once the serving is ending."""
        with self._cond:
            if live.ending:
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
            self._run_steps(live, first)
        except _Cancelled:
            pass
        except Exception:  # noqa: BLE001  a bug must not leave the serving looking busy forever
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
        path = self._known_hosts(live.id)
        lambda_ssh.write_known_hosts(path, live.ip, live.host_key)
        endpoint_id = live.endpoint_id
        try:
            return Remote(live.ip, self._ssh_key()["path"], path, lambda: self._secret_values(endpoint_id))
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
            self.ctx.app.update_serving(live.id, instance_id=instance_id, host_key=host_public, launched_at=launched_at,
                                        image_family=IMAGE_FAMILY)
        finally:
            with self._cond:
                live.busy -= 1
                self._cond.notify_all()
        return {"instance_id": instance_id}

    def _step_boot(self, live: _Live) -> dict:
        client = self._client()
        start = _epoch(live.launched_at) or self.clock()
        seen = None
        while True:
            try:
                inst = client.instance(live.instance_id)
            except LambdaError as e:
                if e.code == "key_rejected":
                    raise _StepFail(e.code)
                inst = {}  # unreachable or busy for now: ask again
            if inst is None:
                raise _StepFail("gone")
            status = inst.get("status")
            if status == "active" and inst.get("ip"):
                first = _epoch(inst.get("first_healthy"))
                self._put(live, ip=inst["ip"], lambda_status=status,
                          first_healthy=_iso(first if first is not None else self.clock()))
                return {"lambda_status": status}
            if status in GONE:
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
        detail = {"driver": driver, "gpus": gpus, "gpu_name": res.fields.get("gpu_name"), "compat": major < DRIVER_COMPAT}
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
            # the first real heartbeat, right away: the helper's placeholder says nothing of this user's settings
            hours, idle = settings["watchdog_hours"], settings["idle_minutes"]
            res = remote.run("heartbeat", ["1", "none" if hours is None else hours, "none" if idle is None else idle],
                             timeout=STEP_LIMIT)
            if res.ok:
                self._put(live, last_heartbeat_at=_iso(self.clock()))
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
        start = self.clock()
        while True:
            self._ensure_tunnel(live, remote)
            base = "http://127.0.0.1:%d" % live.local_port
            if _get(base + "/health", key)[0] == 200:
                break
            if self.clock() - start >= HEALTH_LIMIT:
                raise self._vllm_failure(live, remote)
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
