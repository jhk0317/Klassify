"""A fake Lambda Cloud API for tests: serve(state_path) in a thread, or python -m tests.fake_lambda_api --state P --port 0
(prints {"port": N}). All state lives in a JSON file edited under fcntl, so a test can change it while the server runs.

State keys: key, types, instances, ssh_keys, boot_seconds, rate_limit_next, launch_error (null | "capacity" | "quota"),
calls_file (one JSON line {"method", "path", "auth", "body"} per request), delays ({path: seconds} slept before a
request to that path is answered, outside the state lock). An instance may carry forced_status ("terminated",
"unhealthy", "booting", ...), which its GET answers instead of the status its boot time gives.
"""
from __future__ import annotations

import argparse
import copy
import fcntl
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler
from klass_app.server import LocalServer

# name, gpu_description, gpus, cents per hour, regions
_TYPES = [
    ("gpu_1x_rtx6000", "Quadro RTX 6000 (24 GB)", 1, 69, ["us-west-1"]),
    ("gpu_1x_a6000", "RTX A6000 (48 GB)", 1, 109, ["us-west-1"]),
    ("gpu_1x_a10", "A10 (24 GB PCIe)", 1, 129, ["us-east-1"]),
    ("gpu_1x_a100", "A100 (40 GB SXM4)", 1, 199, ["us-west-2"]),
    ("gpu_1x_gh200", "GH200 (96 GB)", 1, 259, ["us-east-3"]),
    ("gpu_1x_h100_pcie", "H100 (80 GB PCIe)", 1, 379, ["us-west-3"]),
    ("gpu_1x_h100_sxm5", "H100 (80 GB SXM5)", 1, 489, []),
    ("gpu_1x_b200", "B200 (180 GB SXM6)", 1, 799, []),
    ("gpu_8x_a100", "A100 (40 GB SXM4)", 8, 1592, ["us-west-2"]),
]
FIXTURE_TYPES = {
    n: {"instance_type": {"name": n, "description": d, "gpu_description": d, "price_cents_per_hour": c,
                          "specs": {"gpus": g}},
        "regions_with_capacity_available": [{"name": r, "description": r} for r in regions]}
    for n, d, g, c, regions in _TYPES
}
DEFAULT_STATE = {"key": "fake-lambda-key-0001", "types": FIXTURE_TYPES, "instances": {}, "ssh_keys": [],
                 "boot_seconds": 0, "rate_limit_next": 0, "launch_error": None, "calls_file": None, "next_id": 1,
                 "delays": {}}


def _locked(state_path):
    f = open(state_path + ".lock", "a")
    fcntl.flock(f, fcntl.LOCK_EX)
    return f


def _read(state_path):
    try:
        with open(state_path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    merged = copy.deepcopy(DEFAULT_STATE)
    merged.update(state)
    return merged


def edit(state_path, fn):
    """Run fn(state) under the lock and save the state; returns fn's result. The file is replaced by a rename, so a
    reader that does not take the lock (the e2e's, a request's delay) sees the old state or the new one, never half."""
    lock = _locked(state_path)
    try:
        state = _read(state_path)
        result = fn(state)
        tmp = "%s.%d.edit" % (state_path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, state_path)
        return result
    finally:
        lock.close()


def _public(inst, boot_seconds):
    out = dict(inst)
    out.pop("forced_status", None)
    ready = time.time() - inst["launched_at"] >= boot_seconds
    out["status"] = inst.get("forced_status") or ("active" if ready else "booting")
    out["ip"] = inst["ip"] if out["status"] in ("active", "unhealthy") else None
    out["first_healthy"] = inst["launched_at"] + boot_seconds if ready else None
    return out


def _handle(state, method, path, body):
    """Returns (status, payload)."""
    def err(status, code, message=""):
        return status, {"error": {"code": code, "message": message or code}}

    if state["rate_limit_next"] > 0:
        state["rate_limit_next"] -= 1
        return err(429, "global/rate-limited")
    if method == "GET" and path == "/instance-types":
        return 200, {"data": state["types"]}
    if method == "POST" and path == "/instance-operations/launch":
        if state["launch_error"] == "capacity":
            return err(400, "instance-operations/launch/insufficient-capacity", "Not enough capacity")
        if state["launch_error"] == "quota":
            return err(400, "global/quota-exceeded", "Quota exceeded")
        n = state["next_id"]
        state["next_id"] = n + 1
        iid = "fake-instance-%04d" % n
        state["instances"][iid] = {
            "id": iid, "name": body.get("name"), "region": {"name": body.get("region_name")},
            "instance_type": dict((state["types"].get(body.get("instance_type_name")) or {}).get("instance_type")
                                  or {"name": body.get("instance_type_name")}),
            "tags": body.get("tags") or [],
            "ip": "203.0.113.%d" % (10 + n), "launched_at": time.time(),
            "ssh_key_names": body.get("ssh_key_names"), "jupyter_token": "fake-jupyter-token",
            "jupyter_url": "https://jupyter.invalid/?token=fake-jupyter-token"}
        return 200, {"data": {"instance_ids": [iid]}}
    if method == "GET" and path == "/instances":
        return 200, {"data": [_public(i, state["boot_seconds"]) for i in state["instances"].values()]}
    if method == "GET" and path.startswith("/instances/"):
        inst = state["instances"].get(path.split("/")[-1])
        if not inst:
            return err(404, "global/object-does-not-exist", "Instance does not exist")
        return 200, {"data": _public(inst, state["boot_seconds"])}
    if method == "POST" and path == "/instance-operations/terminate":
        gone = [i for i in body.get("instance_ids", []) if state["instances"].pop(i, None)]
        return 200, {"data": {"terminated_instances": [{"id": i} for i in gone]}}
    if method == "GET" and path == "/ssh-keys":
        return 200, {"data": state["ssh_keys"]}
    if method == "POST" and path == "/ssh-keys":
        n = state["next_id"]
        state["next_id"] = n + 1
        key = {"id": "fake-sshkey-%04d" % n, "name": body.get("name"), "public_key": body.get("public_key")}
        state["ssh_keys"].append(key)
        return 200, {"data": key}
    if method == "DELETE" and path.startswith("/ssh-keys/"):
        kid = path.split("/")[-1]
        state["ssh_keys"] = [k for k in state["ssh_keys"] if k["id"] != kid]
        return 200, {}
    return err(404, "global/object-does-not-exist", "No such route")


_CLOUDFLARE_PAGE = "<!DOCTYPE html><html><head><title>Access denied</title></head><body>Error 1010: access denied</body></html>"


def make_handler(state_path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _serve(self, method):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                body = json.loads(raw) if raw else None
            except ValueError:
                body = None
            path = self.path.split("?")[0]
            if path.startswith("/api/v1"):
                path = path[len("/api/v1"):]
            auth = self.headers.get("Authorization", "")
            agent = self.headers.get("User-Agent", "")
            lock = _locked(state_path)
            try:
                delay = float((_read(state_path).get("delays") or {}).get(path) or 0)
            finally:
                lock.close()
            if delay:
                time.sleep(delay)  # outside the lock: a test can read and change the state meanwhile

            def run(state):
                if state.get("calls_file"):
                    with open(state["calls_file"], "a", encoding="utf-8") as f:
                        f.write(json.dumps({"method": method, "path": path, "auth": auth, "agent": agent, "body": body}) + "\n")
                if not agent or agent.startswith("Python-urllib"):  # Cloudflare in front of the real API
                    return 403, _CLOUDFLARE_PAGE
                if auth != "Bearer " + state["key"]:
                    return 401, {"error": {"code": "global/invalid-api-key", "message": "Invalid API key"}}
                return _handle(state, method, path, body or {})

            status, payload = edit(state_path, run)
            html = isinstance(payload, str)
            out = payload.encode("utf-8") if html else json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=UTF-8" if html else "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def do_GET(self):
            self._serve("GET")

        def do_POST(self):
            self._serve("POST")

        def do_DELETE(self):
            self._serve("DELETE")

    return Handler


def serve(state_path, port=0):
    """Starts the fake in a daemon thread on 127.0.0.1; returns (server, base_url)."""
    server = LocalServer(("127.0.0.1", port), make_handler(state_path))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, "http://127.0.0.1:%d/api/v1" % server.server_address[1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", required=True)
    ap.add_argument("--port", type=int, default=0)
    args = ap.parse_args()
    server = LocalServer(("127.0.0.1", args.port), make_handler(args.state))
    print(json.dumps({"port": server.server_address[1]}), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
