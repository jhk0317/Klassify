#!/usr/bin/env python3
"""Fail when a built Klassify.app holds plaintext set data.

Usage: python3 scripts/check_bundle.py <path/to/Klassify.app>

A file is a problem when its sha256 (as is, LF- or CRLF-normalised) is a packed-set member hash
from engine/ENGINE_SOURCE.json (tools_v*.json excluded, as in check_public), when it equals the
plaintext seed engine/data/bench-4.3.1.db (which must exist), or when a path segment ends in _set or is named
bench-4.3.1.db. A bundle is also a problem when it lacks the sandbox executor files the app runs (REQUIRED_SANDBOX)
or the AgentDojo runner and its lock (REQUIRED_AGENTDOJO), or lacks the Lambda remote helper (REQUIRED_HELPER, which must
equal the source's), or holds a test fake (FAKE_NAMES), or holds a sandbox CA key (sandbox-ca.key), an
.executor_secret or a sandbox/net/state folder. Anything that cannot be checked (no manifest, unreadable file) is an
error, never clean.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SEED_DB = "bench-4.3.1.db"
REQUIRED_SANDBOX = ("engine/sandbox/executor.py", "engine/sandbox/net/perrun.py", "engine/sandbox/image/ca/Dockerfile")
REQUIRED_AGENTDOJO = ("engine/agentdojo_runner/runner.py", "engine/agentdojo_runner/agentdojo-0.1.35.lock")
REQUIRED_HELPER = "engine/klass_app/lambda_remote.sh"
HELPER_SOURCE = ("klass_app", "lambda_remote.sh")  # under the engine dir
FAKE_NAMES = ("fake_ssh.py", "fake_lambda_api.py", "fake_hf.py", "fake_vllm.py")
FORBIDDEN_NAMES = {"sandbox-ca.key": "sandbox CA key", ".executor_secret": "executor secret"}
FORBIDDEN_NAMES.update({n: "test fake" for n in FAKE_NAMES})


class BundleCheckError(Exception):
    """The bundle could not be checked."""


def _load_check_public():
    spec = importlib.util.spec_from_file_location("check_public", os.path.join(HERE, "check_public.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def scan_bundle(app_path, engine_dir, seed_path=None):
    """Return a sorted list of problem strings; [] means clean. Raises BundleCheckError if unable to check.

    seed_path is the plaintext seed to compare against; default <engine_dir>/data/bench-4.3.1.db. It must exist."""
    cp = _load_check_public()
    if not os.path.isdir(app_path):
        raise BundleCheckError("not a directory: %s" % app_path)
    try:
        with open(os.path.join(engine_dir, "ENGINE_SOURCE.json"), encoding="utf-8") as f:
            manifest = json.load(f)
    except (OSError, ValueError) as e:
        raise BundleCheckError("cannot read ENGINE_SOURCE.json in %s: %s" % (engine_dir, e))
    hashes = cp.set_member_hashes(manifest)
    if not hashes:
        raise BundleCheckError("ENGINE_SOURCE.json lists no packed set members")
    seed_path = seed_path or os.path.join(engine_dir, "data", SEED_DB)
    try:
        with open(seed_path, "rb") as f:
            seed_hash = _sha(f.read())
    except OSError as e:
        raise BundleCheckError("cannot read the plaintext seed %s (build it with npm run engine:seed): %s" % (seed_path, e))

    try:
        with open(os.path.join(engine_dir, *HELPER_SOURCE), "rb") as f:
            helper_hash = _sha(f.read())
    except OSError as e:
        raise BundleCheckError("cannot read the remote helper source in %s: %s" % (engine_dir, e))

    problems = []

    def walk_error(e):
        raise BundleCheckError("cannot read %s: %s" % (e.filename, e))

    for d, dirs, files in os.walk(app_path, onerror=walk_error):
        for name in dirs + files:
            rel = os.path.relpath(os.path.join(d, name), app_path)
            if name.endswith("_set") or name == SEED_DB:
                problems.append("%s\tpath name" % rel)
            if name in FORBIDDEN_NAMES:
                problems.append("%s\t%s" % (rel, FORBIDDEN_NAMES[name]))
            if name == "state" and os.path.basename(d) == "net" and name in dirs:
                problems.append("%s\tsandbox state folder" % rel)
        for name in files:
            path = os.path.join(d, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            rel = os.path.relpath(path, app_path)
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError as e:
                raise BundleCheckError("cannot read %s: %s" % (rel, e))
            if _sha(data) == seed_hash:
                problems.append("%s\tequals the plaintext seed" % rel)
            elif any(_sha(v) in hashes for v in cp.content_variants(data)):
                problems.append("%s\tmatches a packed set member" % rel)
    required = REQUIRED_SANDBOX + REQUIRED_AGENTDOJO
    present = set()
    for d, _dirs, _files in os.walk(app_path, onerror=walk_error):
        present.update(rel for rel in required if os.path.isfile(os.path.join(d, *rel.split("/"))))
    problems.extend("%s\tmissing from the bundle" % rel for rel in required if rel not in present)
    helper_paths = [os.path.join(d, *REQUIRED_HELPER.split("/")) for d, _dirs, _files in os.walk(app_path, onerror=walk_error)]
    found = [p for p in helper_paths if os.path.isfile(p)]
    if not found:
        problems.append("%s\tmissing from the bundle" % REQUIRED_HELPER)
    for path in found:
        try:
            with open(path, "rb") as f:
                same = _sha(f.read()) == helper_hash
        except OSError as e:
            raise BundleCheckError("cannot read %s: %s" % (path, e))
        if not same:
            problems.append("%s\tdiffers from the source" % REQUIRED_HELPER)
    return sorted(problems)


def main(argv=None, out=print):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("app")
    ap.add_argument("--engine", default=os.path.join(os.path.dirname(HERE), "engine"))
    ap.add_argument("--seed", help="plaintext seed to compare against (default engine/data/bench-4.3.1.db)")
    args = ap.parse_args(argv)
    try:
        problems = scan_bundle(args.app, args.engine, seed_path=args.seed)
    except BundleCheckError as e:
        print("check_bundle: %s" % e, file=sys.stderr)
        return 2
    if not problems:
        out("clean")
        return 0
    for p in problems:
        out(p)
    out("%d problem(s)" % len(problems))
    return 1


if __name__ == "__main__":
    sys.exit(main())
