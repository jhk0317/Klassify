"""Start the engine: python -m klass_app --data-dir D --seed S, with KLASS_ENGINE_TOKEN in the environment.

Prints exactly one line on stdout once listening: {"event": "ready", "port": N, "engine_version": "...", "pid": P}.
Exits when stdin reaches EOF, so a crashed or killed parent never leaves the engine running.
"""
import argparse
import json
import os
import sys
import threading

from .seed import SeedError
from .server import build_context, make_server


def _exit_on_stdin_eof():
    try:
        while sys.stdin.read(4096):
            pass
    finally:
        os._exit(0)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="klass_app")
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--seed", required=True)
    args = ap.parse_args(argv)
    token = os.environ.get("KLASS_ENGINE_TOKEN")
    if not token:
        print("KLASS_ENGINE_TOKEN is not set", file=sys.stderr)
        sys.exit(2)
    out = sys.stdout
    sys.stdout = sys.stderr  # stdout is for the ready line alone: the workers may print
    # No workers yet: a batch resumed now would call models before the main process has sent the keys. Main starts
    # them with POST /v1/workers/start once it has.
    try:
        ctx = build_context(os.path.abspath(args.data_dir), os.path.abspath(args.seed), workers=False)
    except SeedError as e:
        print("seed: %s" % e, file=sys.stderr)
        sys.exit(3)
    server = make_server(token, ctx)
    threading.Thread(target=_exit_on_stdin_eof, daemon=True).start()
    out.write(json.dumps({"event": "ready", "port": server.server_address[1],
                                 "engine_version": ctx.engine_version, "pid": os.getpid()}) + "\n")
    out.flush()
    server.serve_forever()


if __name__ == "__main__":
    main()
