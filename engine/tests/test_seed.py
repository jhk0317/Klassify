import json
import os
import tempfile
import unittest

from bench.store import Store
from klass_app.seed import SET_ID, SET_VERSION, ensure_data
from tests.helpers import seed_path

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class SeedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path = seed_path()

    def test_build_counts(self):
        store = Store(self.path)
        try:
            rows = store.rows(SET_ID, SET_VERSION)
            self.assertEqual(len(rows), 299)
            self.assertEqual(sum(len(r["data"]["arms"]) for r in rows), 757)
        finally:
            store.close()

    def test_meta_written(self):
        with open(os.path.join(ENGINE, "ENGINE_SOURCE.json"), encoding="utf-8") as f:
            version = json.load(f)["engine_version"]
        store = Store(self.path)
        try:
            self.assertEqual(store.get_meta("app:set"), "klass-injection@4.3.1")
            self.assertEqual(store.get_meta("app:engine_version"), version)
            self.assertGreater(int(store.get_meta("app:longest_first_request_chars")), 0)
        finally:
            store.close()

    def test_ensure_data_copies_once(self):
        d = tempfile.mkdtemp(prefix="klass-data-")
        db = ensure_data(d, self.path)
        self.assertEqual(db, os.path.join(d, "bench.db"))
        store = Store(db)
        store.set_meta("app:test-marker", "kept")
        store.close()
        self.assertEqual(ensure_data(d, self.path), db)
        store = Store(db)
        try:
            self.assertEqual(store.get_meta("app:test-marker"), "kept")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
