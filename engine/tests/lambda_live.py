"""One live round trip on a real Lambda GPU, and the cleanup that always ends it (phase 4, Task 19).

run_live() is the body: it launches the cheapest of TYPES with stock, waits for the server and the full probe-1, runs a
batch of six rows, closes the engine and opens it again to see the same instance picked up, and (with a Hugging Face
token) downloads a gated repository on the same instance. Whatever happens, its finally path closes the engine and runs
cleanup(), which terminates the instance by the ids it knows and by the install tag, through the Lambda client alone, so
it works with a broken manager. tests/test_lambda_live_cleanup.py runs all of it against the fakes; tests/test_lambda_live.py
runs it for real, only with KLASS_LAMBDA_LIVE=1 and KLASS_LAMBDA_LIVE_KEY.

The deadline (pre-flight F24) is checked in each of run_live's own waits and raises DeadlineExceeded in the calling thread.
The record (timings, GPU type, region, driver, compat, pass/fail) is written only when record_path is given. Neither a key,
an instance address nor a host key goes into the record, into a message or onto the screen.
"""
from __future__ import annotations

import json
import os
import secrets
import sys
import time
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
RECORD_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                           ".superpowers", "phase4-record", "live.json")


class LiveFailure(Exception):
    """The live run went wrong; the message names the step and a code, never a key, an address or a log."""


class DeadlineExceeded(LiveFailure):
    pass


class NoStock(LiveFailure):
    pass


def install_id(data_dir: str) -> str:
    return lambda_ssh.install_id(data_dir)


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


# --- the cleanup ----------------------------------------------------------------------------------------------------

def cleanup(client: LambdaClient, install_id: str, known_ids: list, *, wait: float = 300, poll: float = 3.0) -> list:
    """Terminate known_ids and every instance tagged klassify-install=<install_id>, and wait up to `wait` s until each is
    terminated or gone. Returns the ids confirmed ended. Never raises: what could not be done is printed to stderr with the
    dashboard link."""
    try:
        return _cleanup(client, install_id, known_ids, wait, poll)
    except BaseException as e:  # noqa: BLE001  the last resort: a cleanup that raises would hide the test's own failure
        _say("cleanup: stopped by %s; look at %s" % (type(e).__name__, DASHBOARD))
        return []


def _cleanup(client, install_id, known_ids, wait, poll) -> list:
    problems = []
    ids = [i for i in dict.fromkeys(known_ids or []) if i]
    try:
        for inst in client.instances():
            if inst["tags"].get("klassify-install") == install_id and inst["status"] not in GONE and inst["id"] not in ids:
                ids.append(inst["id"])
    except Exception as e:  # noqa: BLE001
        problems.append("could not list the instances (%s)" % _why(e))
    if not ids and not problems:
        return []
    ended = []
    pending = list(ids)
    deadline = time.monotonic() + max(0.0, wait)
    sent = False
    while pending:
        if not sent:
            try:
                client.terminate(pending)
                sent = True
            except Exception as e:  # noqa: BLE001  sent again on the next round
                problems.append("could not terminate (%s)" % _why(e))
        for iid in list(pending):
            try:
                inst = client.instance(iid)
            except Exception:  # noqa: BLE001
                continue
            if inst is None or inst.get("status") in ("terminated", "preempted"):
                pending.remove(iid)
                ended.append(iid)
        if not pending or time.monotonic() >= deadline:
            break
        time.sleep(poll)
    if pending or problems:
        left = len(pending)
        _say("cleanup: %d instance(s) not confirmed terminated%s; look at %s"
             % (left, "" if not problems else " (" + "; ".join(sorted(set(problems))) + ")", DASHBOARD))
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
    """The cheapest of `types` with stock: {"name", "region", "price_cents_per_hour"}."""
    have = [t for t in client.instance_types() if t["name"] in types and t["regions"]]
    if not have:
        raise NoStock("none of %s has stock right now" % ", ".join(types))
    cheapest = min(have, key=lambda t: (t["price_cents_per_hour"] or 0, t["name"]))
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


def _failure(row) -> LiveFailure:
    step = int(row["step"] or 1)
    return LiveFailure("the serving is %s at step %d (%s), reason %s"
                       % (row["status"], step, STEP_NAMES[min(max(step, 1), len(STEP_NAMES)) - 1], row["reason"]))


def _wait_ready(ctx, serving_id, dl, what):
    def reached():
        row = ctx.app.serving(serving_id)
        if row["status"] == "ready":
            return row
        if row["status"] not in STEP_STATUS and row["status"] not in ("lost", "unknown"):
            raise _failure(row)
        return None
    return dl.wait(what, reached)


def _probe(ctx, probe_id, dl, since):
    probe = dl.wait("the probe ran", lambda: (lambda p: p if p and p["status"] != "running" else None)(ctx.app.probe(probe_id)))
    result = probe.get("result") or {}
    return {"ok": probe["status"] == "done" and bool(result.get("ok")), "status": probe["status"],
            "passed": result.get("passed"), "total": result.get("total"),
            "checks": [{"n": c.get("n"), "status": c.get("status")} for c in result.get("checks") or []],
            "seconds": round(time.monotonic() - since, 1)}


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
        if b["status"] in ("queued", "running") or (b["status"] == "paused" and code in (None, "lambda_prep", "lambda_queue")):
            return None  # going, or held while the server is prepared
        raise LiveFailure("the batch is %s (%s)" % (b["status"], code))
    dl.wait("the batch ran", finished)
    results = ctx.store.batch_results(bid)
    errors = [r for r in results if r["status"] != "done" or r["verdict"] == "ERROR"]
    return {"status": "done", "rows": len(rows), "runs": len(results), "errors": len(errors),
            "retried": len([r for r in results if (r["attempts"] or 1) > 1]),
            "seconds": round(time.monotonic() - started, 1)}


def _gated_download(ctx, serving_id, hf_token, repo, dl):
    """The helper's download step for a gated repository on the instance that is up: the token goes by stdin, and the
    helper must say it cleared it."""
    check = hf_check.check(repo, hf_token, min_context=0)
    if not check.get("sha"):
        raise LiveFailure("Hugging Face did not answer for the gated repository")
    mgr = ctx.lambda_mgr
    remote = mgr._remote(mgr._live[serving_id])
    started = time.monotonic()
    dl.check("the gated download was about to start")
    res = remote.run("download", [IMAGE, repo, check["sha"]] + list(DOWNLOAD_EXCLUDE), stdin_lines=[hf_token],
                     timeout=min(DOWNLOAD_LIMIT, max(1.0, dl.remaining())))
    dl.check("the gated download ran")
    if not res.ok:
        raise LiveFailure("the gated download failed (code %s)" % (res.code,))
    return {"repo": repo, "token_cleared": res.fields.get("token_cleared") == "1",
            "token_left": res.fields.get("token_left") == "1", "seconds": round(time.monotonic() - started, 1)}


def run_live(tmp: str, key: str, *, deadline: float, client_factory=LambdaClient, hf_token: Optional[str] = None,
             gated_repo: str = GATED_REPO, record_path: Optional[str] = None, manager_kwargs: Optional[dict] = None,
             poll: float = 2.0, cleanup_wait: float = 300, model: str = MODEL, revision: str = REVISION,
             types=TYPES) -> dict:
    """The round trip; returns what it measured (see the record) with "terminated", the ids its cleanup ended. Raises
    LiveFailure (DeadlineExceeded, NoStock) or whatever broke; the instance is terminated either way. manager_kwargs
    replaces the manager's pacing (the fakes use 0.05 s); the live run keeps the defaults."""
    dl = _Deadline(deadline, poll)
    data_dir = os.path.join(tmp, "data")
    install = install_id(data_dir)
    client = client_factory(key)
    vllm_key = secrets.token_hex(16)
    result = {"outcome": "fail"}
    ctx = None
    ids = []
    try:
        chosen = pick_type(client, types)
        result.update(instance_type=chosen["name"], region=chosen["region"],
                      price_cents_per_hour=chosen["price_cents_per_hour"])
        ctx = _open(data_dir, key, hf_token, manager_kwargs)
        endpoint = add_lambda_endpoint(ctx, model, vllm_key, revision=revision)
        endpoint_id = endpoint["id"]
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
        mgr = ctx.lambda_mgr
        log = mgr._remote(mgr._live[serving_id]).run("vllm_log", timeout=60)
        result["vllm_key_in_log"] = "[key]" in (log.out + log.err)  # the remote output is redacted: the marker is the key
        result["probe"] = _probe(ctx, ready["probe_id"], dl, started + ready_after)
        result["batch"] = _batch(ctx, endpoint_id, dl)

        closed = time.monotonic()
        ctx.close()
        ctx = None
        ctx = _open(data_dir, key, hf_token, manager_kwargs, vllm_key)
        again = _wait_ready(ctx, serving_id, dl, "the server was picked up again")
        dl.wait("the tunnel came back", lambda: ctx.lambda_mgr.current(endpoint_id))
        result["reattached"] = again["id"] == serving_id and again["instance_id"] == ready["instance_id"]
        result["servings"] = len(ctx.app.servings(endpoint_id))
        result["reattach_seconds"] = round(time.monotonic() - closed, 1)
        if hf_token:
            result["gated_download"] = _gated_download(ctx, serving_id, hf_token, gated_repo, dl)
        result["outcome"] = "pass"
    except BaseException as e:
        result["outcome"] = "fail: " + type(e).__name__
        raise
    finally:
        try:
            if ctx is not None:
                ids.extend(s["instance_id"] for s in ctx.app.servings() if s["instance_id"])
        except Exception:  # noqa: BLE001
            pass
        try:
            if ctx is not None:
                ctx.close()
        except Exception as e:  # noqa: BLE001  the cleanup below does not need it
            _say("closing the engine failed (%s)" % type(e).__name__)
        result["terminated"] = cleanup(client, install, ids, wait=cleanup_wait, poll=max(poll, 0.05))
        if record_path:
            _write_record(record_path, result, [key, hf_token, vllm_key])
    return result


def _write_record(path: str, result: dict, secret_values: list) -> None:
    """Timings, GPU type, region, driver, compat and pass/fail only: no key, no address, no host key, no id."""
    keep = ("outcome", "instance_type", "region", "price_cents_per_hour", "gpu", "gpus", "driver", "compat",
            "steps_seconds", "launch_to_active_seconds", "launch_to_ready_seconds", "vllm_key_in_log", "reattached",
            "servings", "reattach_seconds")
    record = {k: result[k] for k in keep if k in result}
    record["recorded_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    record["model"], record["revision"] = MODEL, REVISION
    if "probe" in result:
        record["probe"] = {k: result["probe"][k] for k in ("ok", "status", "passed", "total", "seconds")}
    if "batch" in result:
        record["batch"] = dict(result["batch"])
    if "gated_download" in result:
        record["gated_download"] = {k: result["gated_download"][k] for k in ("token_cleared", "token_left", "seconds")}
    record["terminated"] = len(result.get("terminated") or [])
    text = json.dumps(record, indent=2, sort_keys=True)
    if any(v and v in text for v in secret_values):
        return  # never: the fields above hold none; a record with a key in it is not written
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    except OSError as e:
        _say("the record was not written (%s)" % type(e).__name__)
