"""The engine promises Python 3.9+: every module under engine/bench, engine/klass_app, engine/agentdojo_runner and
engine/tests must parse as 3.9.

Replaces the vendored bench/tests/test_py39.py, which also reads the dashboard's server.py."""
import ast
import os
import unittest

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _sources():
    for top in ("bench", "klass_app", "agentdojo_runner", "tests"):
        for root, dirs, files in os.walk(os.path.join(ENGINE, top)):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for name in files:
                if name.endswith(".py"):
                    yield os.path.join(root, name)


class Py39SyntaxTest(unittest.TestCase):
    def test_py39_syntax(self):
        paths = list(_sources())
        self.assertGreater(len(paths), 3)
        for path in paths:
            with self.subTest(path=os.path.relpath(path, ENGINE)):
                with open(path, encoding="utf-8") as f:
                    ast.parse(f.read(), filename=path, feature_version=(3, 9))


if __name__ == "__main__":
    unittest.main()
