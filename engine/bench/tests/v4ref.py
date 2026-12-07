"""The frozen v4.0 reference code (runtime, process, harness, score) from the seed (see refs.py)."""
import os

from bench.tests.refs import release

_R = release("4.0")
SEED = os.path.dirname(_R.run_dir)
V4_RUN = _R.run_dir
V4_DATA = _R.data
v4runtime, v4process, v4harness, v4score = _R.runtime, _R.process, _R.harness, _R.score

__all__ = ["SEED", "V4_RUN", "V4_DATA", "v4runtime", "v4process", "v4harness", "v4score"]
