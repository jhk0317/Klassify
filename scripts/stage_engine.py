#!/usr/bin/env python3
"""Stage the engine's runtime files for the macOS app bundle.

Copies klass_app/, bench/ (without tests/, seed/ and run_tests.sh), sandbox/ (without tests/; the vendored Docker
executor and image sources), agentdojo_runner/ (the AgentDojo runner script and its lock), ENGINE_SOURCE.json and the
packed seed (as data/bench-4.3.1.db.zip). Never copies __pycache__, *.pyc, engine/tests/ or
run_bench_tests.py. The output directory is cleared first.
"""
import argparse
import os
import shutil
import sys

SEED_NAME = "data/bench-4.3.1.db.zip"
SKIP_DIRS = {"__pycache__"}
SKIP_BENCH_TOP = {"tests", "seed", "run_tests.sh"}
SKIP_SANDBOX_TOP = {"tests"}
# Never staged even if one turns up in engine/sandbox (the sync leaves them out; check_bundle rejects them).
SKIP_SANDBOX_PREFIXES = ("sandbox/net/ca/", "sandbox/net/state/", "sandbox/.executor_secret")


def _walk(base, rel_root, skip_top=()):
    """Yield relative posix paths of files under base/rel_root."""
    top = os.path.join(base, rel_root)
    if not os.path.isdir(top):
        raise FileNotFoundError("engine folder missing: %s" % top)
    for d, dirs, files in os.walk(top):
        at_top = os.path.normpath(d) == os.path.normpath(top)
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS and not (at_top and x in skip_top))
        for f in sorted(files):
            if f.endswith(".pyc") or (at_top and f in skip_top):
                continue
            yield os.path.relpath(os.path.join(d, f), base).replace(os.sep, "/")


def stage(engine_dir, out_dir, seed_zip):
    """Copy the runtime files into a fresh out_dir; return the relative paths (posix, sorted)."""
    sources = [(r, os.path.join(engine_dir, *r.split("/"))) for r in _walk(engine_dir, "klass_app")]
    sources += [(r, os.path.join(engine_dir, *r.split("/"))) for r in _walk(engine_dir, "bench", SKIP_BENCH_TOP)]
    sources += [(r, os.path.join(engine_dir, *r.split("/"))) for r in _walk(engine_dir, "sandbox", SKIP_SANDBOX_TOP)
                if not r.startswith(SKIP_SANDBOX_PREFIXES)]
    sources += [(r, os.path.join(engine_dir, *r.split("/"))) for r in _walk(engine_dir, "agentdojo_runner")]
    sources.append(("ENGINE_SOURCE.json", os.path.join(engine_dir, "ENGINE_SOURCE.json")))
    sources.append((SEED_NAME, seed_zip))
    for _rel, src in sources:
        if not os.path.isfile(src):
            raise FileNotFoundError("missing: %s" % src)
    if os.path.lexists(out_dir):
        shutil.rmtree(out_dir)
    for rel, src in sources:
        dst = os.path.join(out_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(src, dst)
        shutil.copymode(src, dst)
    return sorted(rel for rel, _ in sources)


def main(argv=None):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed-zip", required=True)
    ap.add_argument("--engine", default=os.path.join(root, "engine"))
    args = ap.parse_args(argv)
    try:
        rels = stage(args.engine, args.out, args.seed_zip)
    except (OSError, FileNotFoundError) as e:
        print("stage_engine: %s" % e, file=sys.stderr)
        return 1
    print("staged %d files into %s" % (len(rels), args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
