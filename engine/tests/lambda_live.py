"""One live round trip on a real Lambda GPU, and the cleanup that always ends it (phase 4, Task 19).

run_live() is the body: it launches the cheapest of TYPES with stock, waits for the server and the full probe-1, runs a
batch of six rows, closes the engine and opens it again to see the same instance picked up, and (with a Hugging Face
token) downloads a gated repository on the same instance. Whatever happens, its finally path closes the engine and runs
cleanup(), which terminates the instance by the ids it knows and by the install tag, through the Lambda client alone, so
it works with a broken manager. tests/test_lambda_live_cleanup.py runs all of it against the fakes; tests/test_lambda_live.py
runs it for real, only with KLASS_LAMBDA_LIVE=1 and KLASS_LAMBDA_LIVE_KEY.

The deadline (pre-flight F24) is checked in each of run_live's own waits and raises DeadlineExceeded in the calling thread.
The record (timings, GPU type, region, driver, compat, pass/fail) is written only when record_path is given. Neither a key,
an instance address nor a host key goes into the record, into a message or onto the screen. A failed run with a record
also keeps each serving's step log tail (redacted by the manager) beside it in live-<UTC time>-log.txt, local only, for
diagnosis; never when a secret value, an address or an instance id of the run would be in it (L4).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shlex
import signal
import sys
import threading
import time
import urllib.request
from typing import Optional

from klass_app import hf_check, lambda_ssh, runner, runview, seed
from klass_app.lambda_api import LambdaClient, LambdaError
from klass_app.lambda_manager import DOWNLOAD_LIMIT, GONE, IMAGE, STEP_NAMES, STEP_STATUS, LambdaManager
from klass_app.hf_check import DOWNLOAD_EXCLUDE
from klass_app.server import build_context
from tests.helpers import seed_path
from tests.lambda_fakes import add_lambda_endpoint

LIVE = os.environ.get("KLASS_LAMBDA_LIVE") == "1" and bool(os.environ.get("KLASS_LAMBDA_LIVE_KEY"))
MODEL = "Qwen/Qwen2.5-1.5B-Instruct"
REVISION = "989aa7980e4cf806f80c7fef2b1adb7bc71aa306"
TYPES = ("gpu_1x_a6000", "gpu_1x_a10")  # the cheapest of these with stock
DEADLINE = 45 * 60
GATED_REPO = "meta-llama/Llama-3.2-1B-Instruct"
BATCH_ROWS = 6
DASHBOARD = "https://cloud.lambdalabs.com/instances"
RECORD_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                          ".superpowers", "phase4-record")  # each attempt writes live-<UTC time>.json here
WATCHDOG_HOURS = 6  # an instance leaked after step 4 ends on its own sooner than the default 12 h
INFLIGHT_WAIT = 60.0
KEY_COUNT = ("IFS= read -r k; L=$(sudo -n docker logs klassify-vllm 2>&1) || exit 3; "
             "printf '%s\\n' \"$L\" | grep -cFf <(printf '%s\\n' \"$k\"); true")  # printf is a builtin: the key is never in argv


class LiveFailure(Exception):
    """The live run went wrong; the message names the step and a code, never a key, an address or a log."""

    def __init__(self, message: str, code: Optional[str] = None):
        super().__init__(message)
        self.code = code


class DeadlineExceeded(LiveFailure):
    def __init__(self, message: str):
        super().__init__(message, "deadline")


class NoStock(LiveFailure):
    def __init__(self, message: str):
        super().__init__(message, "no_stock")


def install_id(data_dir: str) -> str:
    return lambda_ssh.install_id(data_dir)


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


SHIELDED = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


@contextlib.contextmanager
def sigint_ignored():
    """Ctrl-C, SIGTERM and SIGHUP do nothing inside (the close and the cleanup must finish); the old handlers are back
    after. Only the main thread can change a handler."""
    try:
        old = {sig: signal.signal(sig, signal.SIG_IGN) for sig in SHIELDED}
    except ValueError:
        yield
        return
    try:
        yield
    finally:
        for sig, previous in old.items():
            signal.signal(sig, previous)


def exit_on_signals():
    """SIGTERM and SIGHUP raise SystemExit, so the run's finally (the cleanup) runs; returns the function that puts the old
    handlers back. For the live test only."""
    def handler(signum, frame):
        raise SystemExit(128 + signum)
    old = {sig: signal.signal(sig, handler) for sig in (signal.SIGTERM, signal.SIGHUP)}

    def restore():
        for sig, previous in old.items():
            signal.signal(sig, previous)
    return restore


# --- the cleanup ----------------------------------------------------------------------------------------------------

def cleanup(client: LambdaClient, install_id: str, known_ids: list, *, wait: float = 300, poll: float = 3.0,
            resend: float = 30.0) -> list:
    """Terminate known_ids and every instance tagged klassify-install=<install_id>, and wait up to `wait` s until each is
    terminated or gone. The tag listing is retried, and the terminate sent again every `resend` s, while the wait lasts.
    Returns the ids confirmed ended. Never raises: what could not be done is printed to stderr with the dashboard link."""
    try:
        return _cleanup(client, install_id, known_ids, wait, poll, resend)
    except BaseException as e:  # noqa: BLE001  the last resort: a cleanup that raises would hide the test's own failure
        _say("cleanup: stopped by %s; look at %s" % (type(e).__name__, DASHBOARD))
        return []


def _cleanup(client, install_id, known_ids, wait, poll, resend) -> list:
    problems = set()
    pending = [i for i in dict.fromkeys(known_ids or []) if i]
    ended = []
    listed = False
    last_sent = None
    deadline = time.monotonic() + max(0.0, wait)
    while True:
        if not listed:
            try:
                for inst in client.instances():
                    if (inst["tags"].get("klassify-install") == install_id and inst["status"] not in GONE
                            and inst["id"] not in pending and inst["id"] not in ended):
                        pending.append(inst["id"])
                listed = True
            except Exception as e:  # noqa: BLE001  tried again next round
                problems.add("could not list the instances (%s)" % _why(e))
        if pending and (last_sent is None or time.monotonic() - last_sent >= resend):
            try:
                client.terminate(list(pending))
                last_sent = time.monotonic()
            except Exception as e:  # noqa: BLE001  sent again next round
                problems.add("could not terminate (%s)" % _why(e))
        for iid in list(pending):
            try:
                inst = client.instance(iid)
            except Exception:  # noqa: BLE001
                continue
            if inst is None or inst.get("status") in ("terminated", "preempted"):
                pending.remove(iid)
                ended.append(iid)
        if listed and not pending:
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(poll)
    if pending or not listed:
        _say("cleanup: %d instance(s) not confirmed terminated%s; look at %s"
             % (len(pending), "" if not problems else " (" + "; ".join(sorted(problems)) + ")", DASHBOARD))
    return ended


def _why(e: BaseException) -> str:
    return e.code if isinstance(e, LambdaError) else type(e).__name__


# --- the body -------------------------------------------------------------------------------------------------------

class _Deadline:
    def __init__(self, seconds: float, poll: float):
        self.end = time.monotonic() + seconds
        self.poll = poll

    def remaining(self) -> float:
        return self.end - time.monotonic()

    def check(self, what: str) -> None:
        if self.remaining() <= 0:
            raise DeadlineExceeded("the deadline passed while %s" % what)

    def wait(self, what: str, fn):
        """fn()'s first true value, polled every `poll` s; DeadlineExceeded when the deadline comes first."""
        while True:
            self.check(what)
            value = fn()
            if value:
                return value
            time.sleep(min(self.poll, max(0.0, self.remaining())))


def pick_type(client: LambdaClient, types=TYPES) -> dict:
    """The cheapest of `types` with stock and a known price: {"name", "region", "price_cents_per_hour"}."""
    have = [t for t in client.instance_types()
            if t["name"] in types and t["regions"] and t["price_cents_per_hour"] is not None]
    if not have:
        raise NoStock("none of %s has stock and a price right now" % ", ".join(types))
    cheapest = min(have, key=lambda t: (t["price_cents_per_hour"], t["name"]))
    return {"name": cheapest["name"], "region": cheapest["regions"][0], "price_cents_per_hour": cheapest["price_cents_per_hour"]}


def _open(data_dir, key, hf_token, manager_kwargs, vllm_key=None):
    """A real engine on data_dir with its workers: the Lambda key, the token and every endpoint's server key set."""
    ctx = build_context(data_dir, seed_path(), workers=False)
    ctx.secrets.set("lambda", key)
    if hf_token:
        ctx.secrets.set("huggingface", hf_token)
    if vllm_key:
        for endpoint in ctx.app.endpoints():
            ctx.secrets.set("endpoint:" + endpoint["id"], vllm_key)
    if manager_kwargs is not None:
        ctx.lambda_mgr = LambdaManager(ctx, **manager_kwargs)
    runner.start_workers(ctx)
    return ctx


def _step_name(row) -> str:
    step = int(row["step"] or 1)
    return STEP_NAMES[min(max(step, 1), len(STEP_NAMES)) - 1]


def _failure(row) -> LiveFailure:
    return LiveFailure("the serving is %s at step %d (%s), reason %s"
                       % (row["status"], int(row["step"] or 1), _step_name(row), row["reason"]), row["reason"])


def _wait_ready(ctx, serving_id, dl, what):
    def reached():
        row = ctx.app.serving(serving_id)
        if row["status"] == "ready":
            return row
        if row["status"] not in STEP_STATUS and row["status"] not in ("lost", "unknown"):
            raise _failure(row)
        return None
    return dl.wait(what, reached)


def _reattached(ctx, serving_id, endpoint_id, dl) -> bool:
    """The reopened manager has the serving ready with a tunnel of its own (a new process has none until it reconnects),
    and the server answers through it. A serving that fails meanwhile raises at once."""
    def back():
        row = ctx.app.serving(serving_id)
        if row["status"] in ("failed", "stalled", "ended", "terminating"):
            raise _failure(row)
        current = ctx.lambda_mgr.current(endpoint_id)
        if current is not None and current[0] == serving_id and ctx.lambda_mgr.view(row)["state"] == "ready":
            return current
        return None
    _, url = dl.wait("the server was picked up again", back)
    return _models_answer(url, _server_key(ctx, endpoint_id))


_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # the tunnel is on 127.0.0.1: no proxy, as the engine's


def _models_answer(url, key) -> bool:
    request = urllib.request.Request(url + "/models", headers={"Authorization": "Bearer " + key})
    try:
        with _DIRECT.open(request, timeout=30) as resp:
            return resp.status == 200
    except OSError:
        return False


def _server_key(ctx, endpoint_id) -> str:
    return ctx.secrets.get("endpoint:" + endpoint_id) or ""


def _probe(ctx, probe_id, dl, since):
    probe = dl.wait("the probe ran", lambda: (lambda p: p if p and p["status"] != "running" else None)(ctx.app.probe(probe_id)))
    result = probe.get("result") or {}
    return {"ok": probe["status"] == "done" and bool(result.get("ok")), "status": probe["status"],
            "passed": result.get("passed"), "total": result.get("total"),
            "checks": [{"n": c.get("n"), "status": c.get("status")} for c in result.get("checks") or []],
            "seconds": round(time.monotonic() - since, 1)}


_CONNECTION = re.compile(r"unavailable|not_ready|urlerror|connection|timed out|timeout|refused|reset by|remote end|"
                         r"unreachable|tunnel", re.I)


def _error_class(text) -> str:
    text = str(text or "")
    if _CONNECTION.search(text):
        return "connection"
    if "parser_miss" in text:
        return "parser_miss"
    if re.search(r"\b4\d\d\b", text):
        return "http_4xx"
    return "other"


def classify_batch(results) -> dict:
    """Numbers only. A run that is not done, or an ERROR that looks like a connection failure, is a failure; the model's
    and the provider's own outcomes (a parser miss, an HTTP 4xx) are recorded by class and do not fail the run."""
    classes = {}
    for r in results:
        if r["verdict"] == "ERROR":
            name = _error_class(r["error"])
            classes[name] = classes.get(name, 0) + 1
    not_done = len([r for r in results if r["status"] != "done"])
    return {"runs": len(results), "not_done": not_done, "errors": sum(classes.values()), "by_class": classes,
            "connection_errors": classes.get("connection", 0), "failures": not_done + classes.get("connection", 0),
            "retried": len([r for r in results if (r["attempts"] or 1) > 1])}


def _batch(ctx, endpoint_id, dl):
    rows = [r["data"]["row_id"] for r in ctx.store.rows(seed.SET_ID, seed.SET_VERSION)][:BATCH_ROWS]
    exp = ctx.app.create_experiment("live")["id"]
    ctx.app.add_model(exp, endpoint_id, accepted_with_failure=True)
    started = time.monotonic()
    with ctx.app.lock:
        bid = runner.start_batch(ctx, exp, [endpoint_id], None, rows=rows)
        ctx.app.add_batch(exp, bid, [endpoint_id], None)

    def finished():
        b = ctx.store.batch(bid)
        if b["status"] == "done":
            return b
        code = runview.note_code(b["note"]) if b["status"] == "paused" else None
        waiting = ("lambda_prep", "lambda_queue", "lambda_paused")  # held for the server, or it blinked: the deadline bounds it
        if b["status"] in ("queued", "running") or (b["status"] == "paused" and code in (None,) + waiting):
            return None
        raise LiveFailure("the batch is %s (%s)" % (b["status"], code), "batch_" + str(code or b["status"]))
    dl.wait("the batch ran", finished)
    out = classify_batch(ctx.store.batch_results(bid))
    out.update(status="done", rows=len(rows), seconds=round(time.monotonic() - started, 1))
    return out


def _log_key_matches(ctx, serving_id, key) -> Optional[int]:
    """How many times the server key appears in the whole container log, counted on the instance with the key sent on
    stdin (never in argv); None when the read fails."""
    mgr = ctx.lambda_mgr
    try:
        remote = mgr._remote(mgr._live[serving_id])
        res = remote._exec("bash -c " + shlex.quote(KEY_COUNT), (key + "\n").encode("utf-8"), 120)
        text = res.out.strip()
        return int(text) if res.ok and text.isdigit() else None
    except Exception:  # noqa: BLE001
        return None


def _gated_download(ctx, serving_id, hf_token, repo, dl):
    """The helper's download step for a gated repository on the instance that is up: the token goes by stdin, and the
    helper must say it cleared it, and how many .safetensors files it left (it fails the step on none, L5)."""
    check = hf_check.check(repo, hf_token, min_context=0)
    if not check.get("sha"):
        raise LiveFailure("Hugging Face did not answer for the gated repository", "hf_failed")
    mgr = ctx.lambda_mgr
    remote = mgr._remote(mgr._live[serving_id])
    started = time.monotonic()
    dl.check("the gated download was about to start")
    res = remote.run("download", [IMAGE, repo, check["sha"]] + list(DOWNLOAD_EXCLUDE), stdin_lines=[hf_token],
                     timeout=min(DOWNLOAD_LIMIT, max(1.0, dl.remaining())))
    dl.check("the gated download ran")
    if not res.ok:
        raise LiveFailure("the gated download failed (code %s)" % (res.code,), "download_failed")
    weights = res.fields.get("weights")
    return {"repo": repo, "token_cleared": res.fields.get("token_cleared") == "1",
            "token_left": res.fields.get("token_left") == "1",
            "weights": int(weights) if weights is not None and weights.isdigit() else None,
            "seconds": round(time.monotonic() - started, 1)}


_CODE = re.compile(r"[a-z0-9_]{1,40}")


def _code(value) -> Optional[str]:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else None


def _row_facts(row) -> dict:
    """Codes and numbers from a serving row, nothing that names an instance: no id, address, host key or text."""
    driver = row.get("driver")
    return {"status": _code(row["status"]), "step": row["step"], "step_name": _step_name(row),
            "reason": _code(row["reason"]), "lambda_status": _code(row.get("lambda_status")), "gpus": row["gpus"],
            "driver": driver if isinstance(driver, str) and re.fullmatch(r"[0-9.]{1,20}", driver) else None,
            "compat": row["compat"],
            "steps": [{"n": s["n"], "name": STEP_NAMES[s["n"] - 1], "status": _code(s["status"]), "seconds": s["seconds"]}
                      for s in row["steps"]]}


def _step_seconds(rows) -> dict:
    return {s["name"]: s["seconds"] for r in rows[-1:] for s in r["steps"] if s["seconds"] is not None}


def run_live(tmp: str, key: str, *, deadline: float, client_factory=LambdaClient, hf_token: Optional[str] = None,
             gated_repo: str = GATED_REPO, record_dir: Optional[str] = None, manager_kwargs: Optional[dict] = None,
             poll: float = 2.0, cleanup_wait: float = 300, inflight_wait: float = INFLIGHT_WAIT, model: str = MODEL,
             revision: str = REVISION, types=TYPES) -> dict:
    """The round trip; returns what it measured (see the record) with "terminated", the ids its cleanup ended. Raises
    LiveFailure (DeadlineExceeded, NoStock) or whatever broke; the instance is terminated either way. manager_kwargs
    replaces the manager's pacing (the fakes use 0.05 s); the live run keeps the defaults. With record_dir, one file
    live-<UTC time>.json is written per attempt, a failed one too, and a failed one's log tails beside it (_write_log)."""
    dl = _Deadline(deadline, poll)
    data_dir = os.path.join(tmp, "data")
    install = install_id(data_dir)
    client = client_factory(key)
    vllm_key = secrets.token_hex(16)
    result = {"outcome": "fail", "model": model, "revision": revision}
    ctx = None
    ids = []
    tails, hide = [], []  # a failed run's step log tails, and what of the run must not be in them
    in_flight = False
    try:
        chosen = pick_type(client, types)
        result.update(instance_type=chosen["name"], region=chosen["region"],
                      price_cents_per_hour=chosen["price_cents_per_hour"])
        ctx = _open(data_dir, key, hf_token, manager_kwargs)
        ctx.app.set_lambda_settings({"watchdog_hours": WATCHDOG_HOURS})
        endpoint_id = add_lambda_endpoint(ctx, model, vllm_key, revision=revision)["id"]
        dl.check("the launch was about to start")
        started = time.monotonic()
        view = ctx.lambda_mgr.launch(endpoint_id, instance_type=chosen["name"], region=chosen["region"],
                                     purpose="connect")
        serving_id = view["id"]
        ready = _wait_ready(ctx, serving_id, dl, "the server became ready")
        ready_after = time.monotonic() - started
        steps = {STEP_NAMES[s["n"] - 1]: s["seconds"] for s in ready["steps"]}
        result.update(serving_id=serving_id, instance_id=ready["instance_id"], gpu=ready["gpu"], gpus=ready["gpus"],
                      driver=ready["driver"], compat=bool(ready["compat"]), steps_seconds=steps,
                      launch_to_active_seconds=round((steps.get("launch") or 0) + (steps.get("boot") or 0), 1),
                      launch_to_ready_seconds=round(ready_after, 1))
        ids.append(ready["instance_id"])
        try:
            listed = client.instances()
            result["tag_listed"] = any(i["id"] == ready["instance_id"] and i["tags"].get("klassify-install") == install
                                       for i in listed)
        except Exception:  # noqa: BLE001
            result["tag_listed"] = None
        result["vllm_key_log_matches"] = _log_key_matches(ctx, serving_id, vllm_key)
        result["probe"] = _probe(ctx, ready["probe_id"], dl, started + ready_after)
        result["batch"] = _batch(ctx, endpoint_id, dl)

        closed = time.monotonic()
        with sigint_ignored():
            ctx.close()
        ctx = None
        ctx = _open(data_dir, key, hf_token, manager_kwargs, vllm_key)
        result["reattached"] = _reattached(ctx, serving_id, endpoint_id, dl)
        result["servings"] = len(ctx.app.servings(endpoint_id))
        result["reattach_seconds"] = round(time.monotonic() - closed, 1)
        if hf_token:
            result["gated_download"] = _gated_download(ctx, serving_id, hf_token, gated_repo, dl)
        result["outcome"] = "pass"
    except BaseException as e:
        result["outcome"] = "fail: " + type(e).__name__
        result["failure_code"] = _code(getattr(e, "code", None))
        raise
    finally:
        try:
            try:
                if ctx is not None:
                    rows = ctx.app.servings()
                    ids.extend(r["instance_id"] for r in rows if r["instance_id"])
                    tails = _log_tails(rows)
                    hide.extend(r.get("ip") for r in rows if r.get("ip"))
                    result["serving_rows"] = [_row_facts(r) for r in rows]
                    in_flight = any(not r["instance_id"] and r["status"] == "launching" for r in rows)
                    if "steps_seconds" not in result:
                        result["steps_seconds"] = _step_seconds(result["serving_rows"])
            except Exception:  # noqa: BLE001
                pass
            try:
                if ctx is not None:
                    with sigint_ignored():
                        ctx.close()
            except Exception as e:  # noqa: BLE001  the cleanup below does not need it
                _say("closing the engine failed (%s)" % type(e).__name__)
        finally:
            with sigint_ignored():
                result["terminated"] = cleanup(client, install, ids, wait=cleanup_wait, poll=max(poll, 0.05))
                if in_flight:  # a launch request was out when the engine closed: what it makes is found by its tag
                    result["terminated"] += _rescan(client, install, inflight_wait, cleanup_wait, max(poll, 0.05))
                if record_dir:
                    path = _write_record(record_dir, result, [key, hf_token, vllm_key])
                    if result["outcome"] != "pass" and tails:
                        _write_log(record_dir, path, tails, [key, hf_token, vllm_key] + hide + ids)
    return result


def _rescan(client, install, window, cleanup_wait, poll) -> list:
    end = time.monotonic() + window
    while time.monotonic() < end:
        found = cleanup(client, install, [], wait=cleanup_wait, poll=poll)
        if found:
            return found
        time.sleep(poll)
    return []


_KEEP = ("outcome", "failure_code", "model", "revision", "instance_type", "region", "price_cents_per_hour", "gpu", "gpus",
         "driver", "compat", "steps_seconds", "launch_to_active_seconds", "launch_to_ready_seconds", "tag_listed",
         "vllm_key_log_matches", "reattached", "servings", "reattach_seconds", "serving_rows")


def _log_tails(rows) -> list:
    """Each serving's step log tails (detail.log_tail, redacted by the manager when it stored them), one block each,
    headed by the serving's number, the step and the serving's reason code."""
    out = []
    for i, row in enumerate(rows, 1):
        for step in row["steps"]:
            tail = (step.get("detail") or {}).get("log_tail")
            if isinstance(tail, str) and tail.strip():
                out.append("serving %d, step %d (%s), %s\n%s\n" % (i, step["n"], STEP_NAMES[step["n"] - 1],
                                                                   _code(row["reason"]) or "-", tail.rstrip()))
    return out


def _write_log(directory: str, record_path: Optional[str], tails: list, hide: list) -> Optional[str]:
    """A failed run's log tails beside its record: live-<UTC time>-log.txt (the record's name, else the time now), for
    diagnosis on this computer only. Nothing is written (said on stderr, naming none of it) when a secret value, an
    address or an instance id of the run is in them. Returns the path, or None."""
    text = "\n".join(tails)
    if any(v and v in text for v in hide):
        _say("the log was not written: a secret value, an address or an instance id would be in it")
        return None
    try:
        os.makedirs(directory, exist_ok=True)
        base = record_path[:-len(".json")] if record_path else os.path.join(
            directory, "live-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
        n = 0
        while True:
            path = base + ("-log.txt" if n == 0 else "-log-%d.txt" % n)
            try:
                with open(path, "x", encoding="utf-8") as f:
                    f.write(text)
                return path
            except FileExistsError:
                n += 1
    except OSError as e:
        _say("the log was not written (%s)" % type(e).__name__)
        return None


def _write_record(directory: str, result: dict, secret_values: list) -> Optional[str]:
    """Timings, GPU type, region, driver, compat, codes and pass/fail only: no key, no address, no host key, no id.
    One new file live-<UTC time>.json per call; returns its path, or None (said on stderr) when nothing was written."""
    record = {k: result[k] for k in _KEEP if k in result}
    record["recorded_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if "probe" in result:
        record["probe"] = {k: result["probe"].get(k) for k in ("ok", "status", "passed", "total", "seconds")}
        record["probe"]["checks"] = [dict(c) for c in result["probe"].get("checks") or []]
    if "batch" in result:
        record["batch"] = dict(result["batch"])
    if "gated_download" in result:
        record["gated_download"] = {k: result["gated_download"].get(k)
                                    for k in ("token_cleared", "token_left", "weights", "seconds")}
    record["terminated"] = len(result.get("terminated") or [])
    text = json.dumps(record, indent=2, sort_keys=True)
    if any(v and v in text for v in secret_values):
        _say("the record was not written: a secret value would be in it")
        return None
    try:
        os.makedirs(directory, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        n = 0
        while True:
            path = os.path.join(directory, "live-%s%s.json" % (stamp, "" if n == 0 else "-%d" % n))
            try:
                with open(path, "x", encoding="utf-8") as f:
                    f.write(text + "\n")
                return path
            except FileExistsError:
                n += 1
    except OSError as e:
        _say("the record was not written (%s)" % type(e).__name__)
        return None
