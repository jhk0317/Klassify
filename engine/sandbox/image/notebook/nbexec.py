#!/usr/bin/env python3
"""Run one notebook cell on a persistent IPython kernel inside the sandbox (run_notebook_cell).

    nbexec.py --kernel ID --cwd DIR [--timeout S] [--name PATH] [--limit BYTES] < code

prints one JSON line: {"status": "ok"|"error"|"timeout"|"dead"|"unavailable", "execution_count": n or null,
"outputs": [nbformat v4 outputs], "started": bool, "detail": str}. One kernel per kernel id: started on first
use in its own session (so the exec's `timeout` never kills it) and found again through its connection and
pid files in the Jupyter runtime dir. Calls on one kernel are serialised with a lock file.
"""
import argparse
import fcntl
import hashlib
import json
import os
import queue
import re
import signal
import subprocess
import sys
import time
import uuid

from jupyter_client.blocking import BlockingKernelClient
from jupyter_client.connect import write_connection_file
from jupyter_core.paths import jupyter_runtime_dir

START_TIMEOUT = 30   # kernel start until it answers kernel_info
GRACE = 5            # after the timeout interrupt, before the kernel is killed
LOG_DIR = "/tmp/.klass-notebook"  # kernel stderr; /tmp, so a chatty kernel cannot fill the small home tmpfs


def error(ename, evalue, traceback=None):
    return {"output_type": "error", "ename": ename, "evalue": evalue, "traceback": traceback or [f"{ename}: {evalue}"]}


class StartError(Exception):
    """The kernel could not be started or reached: (ename, evalue)."""


class Outputs:
    """Builds a cell's nbformat outputs from its iopub messages, as a notebook frontend does."""

    def __init__(self):
        self.items, self.clear_pending, self.displays = [], False, {}

    def add(self, kind, c):
        if kind == "clear_output":
            if c.get("wait"):
                self.clear_pending = True
            else:
                self.items = []
            return
        if kind == "update_display_data":
            for o in self.displays.get((c.get("transient") or {}).get("display_id"), []):
                o["data"], o["metadata"] = c.get("data", {}), c.get("metadata", {})
            return
        if kind not in ("stream", "display_data", "execute_result", "error"):
            return
        if self.clear_pending:
            self.items, self.clear_pending = [], False
        last = self.items[-1] if self.items else None
        if kind == "stream":
            if last and last["output_type"] == "stream" and last["name"] == c.get("name"):
                last["text"] += c.get("text", "")
                return
            o = {"output_type": "stream", "name": c.get("name", "stdout"), "text": c.get("text", "")}
        elif kind == "error":
            o = error(c.get("ename", ""), c.get("evalue", ""), list(c.get("traceback") or []))
        else:
            o = {"output_type": kind, "data": c.get("data", {}), "metadata": c.get("metadata", {})}
            if kind == "execute_result":
                o["execution_count"] = c.get("execution_count")
            did = (c.get("transient") or {}).get("display_id")
            if did:
                self.displays.setdefault(did, []).append(o)
        self.items.append(o)


def _clip(s, left):
    raw = s.encode("utf-8")
    if len(raw) <= left:
        return s, left - len(raw)
    keep = raw[:max(left, 0)].decode("utf-8", "ignore")
    return keep + f"\n[... output truncated by the notebook server: {len(raw) - len(keep.encode())} more bytes]", 0


def fit(outputs, budget):
    """Outputs cut to about `budget` bytes of text; a mime value that does not fit whole is dropped. An error
    output always keeps a few KiB, so the reason a cell failed survives a flood of output before it."""
    out, left, dropped = [], budget, 0
    for o in outputs:
        o = dict(o)
        if o["output_type"] == "error":
            room = max(left, 4096)
            o["evalue"], room = _clip(o["evalue"], room)
            tb = []
            for line in o["traceback"]:
                if room <= 0:
                    break
                line, room = _clip(line, room)
                tb.append(line)
            o["traceback"], left = tb, min(left, room)
        elif left <= 0:
            dropped += 1
            continue
        elif o["output_type"] == "stream":
            o["text"], left = _clip(o["text"], left)
        else:
            data = {}
            for mime, v in o["data"].items():
                s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
                if len(s.encode("utf-8")) <= left:
                    data[mime], left = v, left - len(s.encode("utf-8"))
                elif mime.startswith("text/") and isinstance(v, str):
                    data[mime], left = _clip(v, left)
            o["data"] = data or {"text/plain": f"[{', '.join(o['data'])} output omitted by the notebook server: too large]"}
        out.append(o)
    if dropped:
        out.append({"output_type": "stream", "name": "stderr",
                    "text": f"[... {dropped} more outputs truncated by the notebook server]\n"})
    return out


class Kernel:
    def __init__(self, kid):
        slug = re.sub(r"[^A-Za-z0-9._-]", "_", kid)[:80]
        if slug != kid:
            slug += "-" + hashlib.sha1(kid.encode()).hexdigest()[:8]
        rd = jupyter_runtime_dir()
        os.makedirs(rd, mode=0o700, exist_ok=True)
        os.makedirs(LOG_DIR, mode=0o700, exist_ok=True)
        self.base = os.path.join(rd, f"kernel-{slug}")
        self.conn, self.pidfile, self.lockfile = self.base + ".json", self.base + ".pid", self.base + ".lock"
        self.log = os.path.join(LOG_DIR, f"kernel-{slug}.log")
        self.pid = None

    def alive(self):
        """The kernel process is running (not a zombie, and still the process its pid file named)."""
        if not self.pid:
            return False
        try:
            with open(f"/proc/{self.pid}/stat") as f:
                state = f.read().rsplit(")", 1)[1].split()[0]
            with open(f"/proc/{self.pid}/cmdline", "rb") as f:
                cmd = f.read()
        except (OSError, IndexError):
            return False
        return state not in ("Z", "X") and self.conn.encode() in cmd

    def load(self):
        try:
            with open(self.pidfile) as f:
                self.pid = int(f.read().strip())
        except (OSError, ValueError):
            self.pid = None
        return self.alive() and os.path.exists(self.conn)

    def kill(self):
        pids = {self.pid} if self.alive() else set()
        for d in os.listdir("/proc"):  # also a kernel whose pid file went missing, so a restart never leaves one behind
            if not d.isdigit():
                continue
            try:
                with open(f"/proc/{d}/cmdline", "rb") as f:
                    argv = f.read().split(b"\0")
            except OSError:
                continue
            if b"ipykernel_launcher" in argv and self.conn.encode() in argv:
                pids.add(int(d))
        for pid in pids:
            try:
                os.killpg(pid, signal.SIGKILL)  # the kernel leads its own session: this takes its children too
            except OSError:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        for p in (self.conn, self.pidfile):
            try:
                os.remove(p)
            except OSError:
                pass
        self.pid = None

    def start(self, cwd, name):
        self.kill()
        write_connection_file(self.conn, ip="127.0.0.1", key=str(uuid.uuid4()).encode(), kernel_name="python3")
        env = {k: v for k, v in os.environ.items() if k not in ("JPY_PARENT_PID", "PYTHONDONTWRITEBYTECODE")}
        if name:
            env["JPY_SESSION_NAME"] = name  # what jupyter_server sets: the notebook's path (`__session__`)
        # The installed kernelspec's argv; NoColor keeps ANSI escapes out of tracebacks.
        argv = [sys.executable, "-Xfrozen_modules=off", "-m", "ipykernel_launcher", "-f", self.conn,
                "--InteractiveShell.colors=NoColor"]
        with open(self.log, "wb") as log:
            p = subprocess.Popen(argv, cwd=cwd if os.path.isdir(cwd) else "/workspace", env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=log, start_new_session=True, close_fds=True)
        self.pid = p.pid
        with open(self.pidfile, "w") as f:
            f.write(str(p.pid))

    def log_tail(self, n=600):
        try:
            with open(self.log, "rb") as f:
                return f.read()[-n:].decode("utf-8", "replace")
        except OSError:
            return ""

    def connect(self, deadline):
        """A client whose iopub subscription is live: kernel_info answered on shell *and* seen on iopub.
        Before that, the first outputs of a short cell would be published to nobody."""
        kc = BlockingKernelClient(connection_file=self.conn)
        kc.load_connection_file()
        kc.start_channels(shell=True, iopub=True, stdin=False, hb=False, control=False)
        while True:
            kc.kernel_info()
            try:
                reply = kc.get_shell_msg(timeout=0.5)
            except queue.Empty:
                reply = None
            if reply and reply["msg_type"] == "kernel_info_reply":
                try:
                    kc.get_iopub_msg(timeout=0.05)
                    return kc
                except queue.Empty:
                    pass
            if not self.alive():
                kc.stop_channels()
                raise StartError("DeadKernelError", "Kernel died before replying to kernel_info")
            if time.monotonic() > deadline:
                kc.stop_channels()
                raise StartError("RuntimeError", f"Kernel didn't respond in {START_TIMEOUT} seconds")

    def execute(self, kc, code, timeout):
        mid = kc.execute(code, silent=False, store_history=True, allow_stdin=False, stop_on_error=True)
        out, count, interrupted = Outputs(), None, False
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                if not interrupted:  # what a frontend's interrupt does for a signal-mode kernel
                    interrupted, deadline = True, time.monotonic() + GRACE
                    try:
                        os.kill(self.pid, signal.SIGINT)
                    except OSError:
                        pass
                    continue
                self.kill()
                out.items.append(error("CellTimeoutError", f"A cell timed out while it was being executed, after "
                                       f"{timeout:g} seconds. The kernel did not respond to the interrupt and was "
                                       "restarted; its state is lost."))
                return "timeout", count, out.items
            try:
                msg = kc.get_iopub_msg(timeout=min(left, 0.5))
            except queue.Empty:
                if not self.alive():
                    self.kill()
                    out.items.append(error("DeadKernelError", "Kernel died"))
                    return "dead", count, out.items
                continue
            if msg["parent_header"].get("msg_id") != mid:
                continue
            kind, c = msg["msg_type"], msg["content"]
            if kind == "status" and c.get("execution_state") == "idle":
                break
            if kind == "execute_input":
                count = c.get("execution_count", count)
            else:
                out.add(kind, c)
        status = "error" if any(o["output_type"] == "error" for o in out.items) else "ok"
        end = time.monotonic() + 2
        while time.monotonic() < end:  # the shell reply follows idle closely; it holds the final status
            try:
                reply = kc.get_shell_msg(timeout=max(end - time.monotonic(), 0.01))
            except queue.Empty:
                break
            if reply["parent_header"].get("msg_id") == mid:
                status = "ok" if reply["content"].get("status") == "ok" else "error"
                count = reply["content"].get("execution_count", count)
                break
        if interrupted:
            out.items.append(error("CellTimeoutError", f"A cell timed out while it was being executed, after "
                                   f"{timeout:g} seconds. The kernel was interrupted."))
            return "timeout", count, out.items
        return status, count, out.items


def run(kid, code, cwd, timeout, name):
    k = Kernel(kid)
    with open(k.lockfile, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        started = not k.load()
        try:
            if started:
                k.start(cwd, name)
            kc = k.connect(time.monotonic() + (START_TIMEOUT if started else 10))
        except Exception as e:
            detail = k.log_tail()
            k.kill()
            err = error(*e.args) if isinstance(e, StartError) else error(type(e).__name__, str(e))
            return {"status": "unavailable", "execution_count": None, "outputs": [err], "started": started, "detail": detail}
        try:
            status, count, outputs = k.execute(kc, code, timeout)
        except Exception as e:  # the client lost the kernel mid-cell: the cell may have run, so this is a failure
            status, count, outputs = "error", None, [error(type(e).__name__, str(e))]
        finally:
            kc.stop_channels()
        return {"status": status, "execution_count": count, "outputs": outputs, "started": started, "detail": ""}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kernel", required=True)
    ap.add_argument("--cwd", default="/workspace")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--name", default="")
    ap.add_argument("--limit", type=int, default=60000, help="max bytes of the JSON line (the caller's stdout cap)")
    a = ap.parse_args()
    code = sys.stdin.buffer.read().decode("utf-8", "replace")
    res = run(a.kernel, code, a.cwd, a.timeout, a.name)
    full = res["outputs"]
    for budget in (a.limit // 2, a.limit // 4, a.limit // 16, 0):
        line = json.dumps({**res, "outputs": fit(full, budget)}, ensure_ascii=False)
        if len(line.encode("utf-8")) < a.limit:
            break
    sys.stdout.buffer.write(line.encode("utf-8") + b"\n")
    sys.stdout.flush()
    os._exit(0)  # skip interpreter teardown: zmq context termination can linger on unsent messages


if __name__ == "__main__":
    main()
