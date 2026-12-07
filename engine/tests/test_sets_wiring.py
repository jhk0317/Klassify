"""Every reader of the set files unpacks them first: the seed build, the bench runner and the test helper."""
import os
import tempfile
import unittest
from unittest import mock


class _Stop(Exception):
    pass


class SetsWiringTests(unittest.TestCase):
    def test_build_seed_unpacks_first(self):
        import klass_app.seed as seed
        with mock.patch.object(seed, "unpack", side_effect=_Stop):
            with self.assertRaises(_Stop):
                seed.build_seed(os.path.join(tempfile.mkdtemp(prefix="klass-wiring-"), "x.db"))

    def test_seed_path_unpacks_first(self):
        import tests.helpers as helpers
        saved = helpers._SEED["path"]
        helpers._SEED["path"] = None
        try:
            with mock.patch.object(helpers, "unpack", side_effect=_Stop):
                with self.assertRaises(_Stop):
                    helpers.seed_path()
        finally:
            helpers._SEED["path"] = saved

    def test_bench_runner_unpacks_first(self):
        import run_bench_tests
        with mock.patch.object(run_bench_tests, "unpack", side_effect=_Stop):
            with self.assertRaises(_Stop):
                run_bench_tests.main()


if __name__ == "__main__":
    unittest.main()
