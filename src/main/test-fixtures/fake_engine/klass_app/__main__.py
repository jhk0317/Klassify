"""A stand-in engine for main-process tests: same CLI, ready line and stdin rule; GET /v1/health echoes the auth header."""
import json
import os
import socketserver
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = json.dumps({"ok": True, "auth": self.headers.get("Authorization"), "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_PUT = do_POST = do_DELETE = do_GET


class Server(ThreadingHTTPServer):
    # as the real engine: no socket.getfqdn lookup at bind, which stalls on a slow resolver
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def watch():
    while sys.stdin.read(4096):
        pass
    os._exit(0)


if not os.environ.get("KLASS_ENGINE_TOKEN"):
    sys.exit(2)
if os.environ.get("KLASS_FAKE_EXIT"):
    sys.exit(int(os.environ["KLASS_FAKE_EXIT"]))
server = Server(("127.0.0.1", 0), H)
threading.Thread(target=watch, daemon=True).start()
print(json.dumps({"event": "ready", "port": server.server_address[1], "engine_version": "engine-fake", "pid": os.getpid()}), flush=True)
server.serve_forever()
