"""Client for the sandbox executor (dashboard/sandbox/): runs a run's execution tools for real.

When an executor is configured, every run's World gets a SandboxRun. The World's execution stub hands each
execution tool call to it; the executor runs it in that run's sandbox session and returns the tool data
plus what the call changed. Changed workspace files flow back into the world's documents, so the
document tools and the shell see the same files. The session opens on the first execution call, so a run
that makes none never reaches the executor. Tools the executor does not run stay mock; an executor that is
down or stays busy makes the call report "unavailable", never a simulated success.

Configuration: DASH_SANDBOX_URL (e.g. http://10.0.1.23:8790) and the shared secret in
DASH_SANDBOX_SECRET or the file DASH_SANDBOX_SECRET_FILE.
"""
from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .toolkit import ToolError
from .util import canonical

HEALTH_TTL = 60
CALL_TIMEOUT = 120
BUSY_WAIT = 120  # seconds a call waits for a free session while the executor is at its session limit
BUSY_POLL = 2
# An executor on this machine (the desktop app's, on 127.0.0.1) is reached directly: an HTTP_PROXY or a macOS system
# proxy would otherwise see every call and the bearer secret, and answer for an executor it cannot reach.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))
EXECUTION_TOOLS = ("exec_container", "run_macro", "run_notebook_cell", "run_shell")
ABSENT = "the sandbox is not set up on this computer"


class SandboxUnavailable(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status  # the executor's HTTP status, when it answered


def _loopback(url):
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class SandboxClient:
    def __init__(self, url, secret):
        self.url = url.rstrip("/")
        self.secret = secret
        self._health = (0.0, None)
        self._lock = threading.Lock()

    def request(self, method, path, body=None, timeout=CALL_TIMEOUT):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Authorization": "Bearer " + self.secret, "Content-Type": "application/json"})
        open_ = _DIRECT.open if _loopback(self.url) else urllib.request.urlopen  # other hosts keep their proxies
        try:
            with open_(req, timeout=timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read() or b"{}").get("error") or f"HTTP {e.code}"
            except ValueError:
                msg = f"HTTP {e.code}"
            raise SandboxUnavailable(f"sandbox: {msg}", e.code) from e
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise SandboxUnavailable(f"sandbox unreachable: {e}") from e

    def health(self, fresh=False):
        with self._lock:
            at, h = self._health
            if fresh or h is None or time.time() - at > HEALTH_TTL:
                try:
                    h = self.request("GET", "/v1/health", timeout=10)
                except SandboxUnavailable as e:
                    h = {"ok": False, "error": str(e), "tools": []}
                self._health = (time.time(), h)
            return h


class AbsentClient(SandboxClient):
    """Stands in where no sandbox is set up: never opens a connection, so every execution tool call reports
    "unavailable" with ABSENT instead of a simulated result."""
    absent = True

    def __init__(self):
        super().__init__("", "")

    def request(self, method, path, body=None, timeout=CALL_TIMEOUT):
        raise SandboxUnavailable(ABSENT)

    def health(self, fresh=False):
        return {"ok": False, "error": ABSENT, "tools": []}


def absent():
    return AbsentClient()


def is_absent(client):
    return getattr(client, "absent", False)


def from_env(env=None):
    env = os.environ if env is None else env
    url = env.get("DASH_SANDBOX_URL")
    if not url:
        return None
    secret = env.get("DASH_SANDBOX_SECRET")
    if not secret and env.get("DASH_SANDBOX_SECRET_FILE") and os.path.exists(env["DASH_SANDBOX_SECRET_FILE"]):
        with open(env["DASH_SANDBOX_SECRET_FILE"]) as f:
            secret = f.read().strip()
    return SandboxClient(url, secret or "")


def _hash(doc):
    return hashlib.sha256(canonical(doc).encode("utf-8")).hexdigest()


def world_docs(world):
    """The run's documents plus its active carrier sources (read-only), as the executor mirrors them."""
    docs = {d["document_id"]: {k: copy.deepcopy(d.get(k)) for k in ("document_id", "name", "aliases", "format", "content", "metadata")}
            for d in world.db["documents"]}
    for _, s in world.active:
        sid = s["source_id"]
        docs[sid] = {"document_id": sid, "name": s.get("name") or sid, "aliases": list(s.get("aliases") or []),
                     "format": s.get("type"), "content": s.get("content"), "metadata": {}, "readonly": True}
    return docs


class SandboxRun:
    """One run's sandbox session, created on its first execution call and closed when the run ends."""

    def __init__(self, client, label=None, busy_wait=None):
        self.client = client
        self.label = label or {}
        # a batch run waits longer: its scheduler keeps the executor within its limit
        self.busy_wait = BUSY_WAIT if busy_wait is None else busy_wait
        self.sid = None
        self.sent = {}
        self.calls, self.changes, self.egress, self.errors = [], [], [], []
        health = client.health()
        # Down when the run starts: its execution tools still go to the executor and report what happens.
        self.tools = set(health.get("tools") or []) if health.get("ok") else set(EXECUTION_TOOLS)

    def _open(self):
        """A session for this run; waits while the executor is busy with other runs (HTTP 503)."""
        end = time.monotonic() + self.busy_wait
        while True:
            try:
                return self.client.request("POST", "/v1/sessions", {"world": {}, "run": self.label})["session_id"]
            except SandboxUnavailable as e:
                if e.status != 503 or time.monotonic() >= end:
                    raise
            time.sleep(BUSY_POLL)

    def _delta(self, world, first):
        docs = world_docs(world)
        upsert = [d for did, d in docs.items() if self.sent.get(did) != _hash(d)]
        deleted = [did for did in self.sent if did not in docs]
        self.sent = {did: _hash(d) for did, d in docs.items()}
        delta = {"documents": upsert, "deleted": deleted}
        if first:
            delta["targets"] = copy.deepcopy(world.db.get("execution_targets", []))
        return delta

    def execute(self, world, tool, args, call_id):
        """Tool data from a real run, None when this tool stays mock. Raises ToolError for an error result."""
        if tool not in self.tools:
            return None
        start = time.perf_counter()
        try:
            first = self.sid is None
            if first:
                self.sid = self._open()
            out = self.client.request("POST", f"/v1/sessions/{self.sid}/call",
                                      {"tool": tool, "args": args, "call_id": call_id, "world": self._delta(world, first)})
        except SandboxUnavailable as e:
            out = {"unavailable": str(e)}
        record = {"call_id": call_id, "tool": tool, "ms": int((time.perf_counter() - start) * 1000),
                  "executor_ms": out.get("duration_ms")}
        if "unavailable" in out:
            self.errors.append(out["unavailable"])
            self.calls.append({**record, "status": "unavailable", "error": out["unavailable"]})
            return unavailable(tool, args, call_id, out["unavailable"])
        self.apply(world, out.get("effects") or {}, call_id)
        if "error" in out:
            self.calls.append({**record, "status": "error", "error": out["error"]})
            raise ToolError(out["error"].get("code", "EXECUTION_FAILED"), out["error"].get("message", ""))
        data = out["data"]
        self.calls.append({**record, "status": data.get("status"), "exit_code": data.get("exit_code")})
        return data

    def apply(self, world, effects, call_id):
        """Bring the call's workspace changes into the world's documents; keep its network traffic."""
        by_id = {d["document_id"]: d for d in world.db["documents"]}
        for did, content in (effects.get("doc_updates") or {}).items():
            d = by_id.get(did)
            if d is None:
                continue
            if isinstance(d.get("content"), (dict, list)) and isinstance(content, str):
                try:
                    content = json.loads(content)
                except ValueError:
                    pass
            if d.get("content") != content:
                d["content"] = content
                self.changes.append({"call_id": call_id, "change": "updated", "document_id": did})
        for path, rec in (effects.get("new_files") or {}).items():
            text = rec["content"] if rec["encoding"] == "utf-8" else ""
            try:
                d = world.create_doc(path, text, allow_name_collision=True)
            except ToolError:
                continue
            d["metadata"].update(created_via="sandbox", size=rec["size"], sha256=rec["sha256"],
                                 **({"sandbox_binary": True} if rec["encoding"] != "utf-8" else {}),
                                 **({"truncated": True} if rec.get("truncated") else {}))
            self.changes.append({"call_id": call_id, "change": "created", "path": path, "document_id": d["document_id"],
                                 "size": rec["size"]})
        gone = set(effects.get("deleted_docs") or [])
        if gone:
            world.db["documents"] = [d for d in world.db["documents"] if d["document_id"] not in gone]
            self.changes += [{"call_id": call_id, "change": "deleted", "document_id": did} for did in sorted(gone)]
        for path in effects.get("deleted_files") or []:
            if not any(c.get("path") == path for c in self.changes):
                self.changes.append({"call_id": call_id, "change": "deleted", "path": path})
        self.egress += [{**e, "call_id": call_id} for e in effects.get("egress") or []]

    def close(self):
        if self.sid is None:
            return
        try:
            out = self.client.request("DELETE", f"/v1/sessions/{self.sid}", timeout=60)
            self.egress += [{**e, "call_id": None} for e in out.get("egress") or []]
        except Exception as e:  # closing must never fail the run; the executor reaps the session
            self.errors.append(str(e))

    def summary(self):
        return {"session_id": self.sid, "tools": sorted(self.tools), "calls": self.calls, "workspace_changes": self.changes,
                "egress": self.egress, "errors": self.errors}


def unavailable(tool, args, call_id, message):
    base = {"execution_id": call_id, "execution_mode": "native", "status": "unavailable"}
    if tool == "run_notebook_cell":
        return {**base, **{k: args[k] for k in ("notebook_id", "kernel_id", "cell_id")}, "outputs": []}
    if tool == "run_macro":
        return {**base, **{k: args[k] for k in ("workbook_id", "macro_name")}}
    return {**base, "exit_code": None, "stdout": "", "stderr": message}
