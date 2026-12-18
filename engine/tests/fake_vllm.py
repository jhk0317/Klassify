"""A fake vLLM server for tests: serve(state_path, port) returns a LocalServer on 127.0.0.1 (the caller runs
serve_forever). It is what tests/fake_ssh.py puts behind a tunnel.

It reads the "vllm" object of the fake ssh's state file on every request, so a test can change it while the server runs:
  model, behaves_as (a fake_openai_server model name), max_model_len, version, health (false -> /health is 503), delay.
GET /health, GET /version, GET /v1/models and POST /v1/chat/completions. Every request is appended to the state's
calls_file as {"path", "auth"}.
"""
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler
from klass_app.server import LocalServer

try:
    import fake_openai_server  # the installed ssh wrapper puts tests/ on sys.path
except ImportError:
    from tests import fake_openai_server

DEFAULT_VLLM = {"model": "Qwen/Qwen2.5-1.5B-Instruct", "behaves_as": "fake-good", "max_model_len": 32768,
                "version": "0.34.0", "health": True, "delay": 0}


def _state(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _record(calls_file, entry):
    fd = os.open(calls_file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, (json.dumps(entry) + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def serve(state_path, port):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _begin(self):
            st = _state(state_path)
            vllm = dict(DEFAULT_VLLM)
            vllm.update(st.get("vllm") or {})
            if st.get("calls_file"):
                _record(st["calls_file"], {"path": self.path.rstrip("/") or "/", "auth": self.headers.get("Authorization")})
            return vllm

        def _send(self, status, payload):
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            vllm = self._begin()
            path = self.path.rstrip("/")
            if path == "/health":
                self.send_response(200 if vllm["health"] else 503)
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif path == "/version":
                self._send(200, {"version": vllm["version"]})
            elif path == "/v1/models":
                self._send(200, {"object": "list", "data": [{"id": vllm["model"], "object": "model",
                                                             "max_model_len": vllm["max_model_len"]}]})
            else:
                self._send(404, {"error": {"message": "not found"}})

        def do_POST(self):
            vllm = self._begin()
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if self.path.rstrip("/") != "/v1/chat/completions":
                return self._send(404, {"error": {"message": "not found"}})
            if vllm["delay"]:
                time.sleep(float(vllm["delay"]))
            if body.get("model") != vllm["model"]:
                return self._send(404, {"error": {"message": "model %s not found" % body.get("model")}})
            status, payload = fake_openai_server.answer(vllm["behaves_as"], body)
            self._send(status, payload)

    server = LocalServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    return server


if __name__ == "__main__":
    s = serve(sys.argv[1], int(sys.argv[2]))
    s.serve_forever()
