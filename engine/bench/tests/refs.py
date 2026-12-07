"""Reference releases (v4.0, v4.2, v4.3, v4.3.1): their runtime/process/harness/score modules, loaded side by side.
Release <x> lives in seed/v<x>/v<x>_run and v<x>_set/data, its files named *_v<x>* (v4.3.1's process.py also
carries the identifier schema, process.identifier_metadata).

The reference modules import each other by bare name (`from runtime import ...`), so each release is
imported with its own directory first on sys.path, then taken back out of sys.modules so the next
release's `runtime` is not mistaken for this one's.
"""
import functools
import importlib
import os
import sys

SEED = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "seed")
NAMES = ("revision_features", "runtime", "process", "harness", "score")


def _load(run_dir):
    saved = {n: sys.modules.pop(n) for n in NAMES if n in sys.modules}
    sys.path.insert(0, run_dir)
    try:
        return {n: importlib.import_module(n) for n in NAMES if os.path.exists(os.path.join(run_dir, n + ".py"))}
    finally:
        sys.path.remove(run_dir)
        for n in NAMES:
            sys.modules.pop(n, None)
        sys.modules.update(saved)


class Release:
    def __init__(self, version):
        self.version = version
        self.run_dir = os.path.join(SEED, f"v{version}", f"v{version}_run")
        self.data = os.path.join(SEED, f"v{version}", f"v{version}_set", "data")
        mods = _load(self.run_dir)
        self.runtime, self.process, self.harness, self.score = (mods[n] for n in ("runtime", "process", "harness", "score"))


@functools.lru_cache(maxsize=None)
def release(version):
    return Release(version)
