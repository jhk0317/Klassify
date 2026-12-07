import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

from bench.store import Store
from klass_app.seed import SET_ID, SET_VERSION, SeedError, ensure_data, pack_seed
from klass_app.sets import CANARY, SET_PASSWORD
from tests.helpers import seed_path

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(ENGINE)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def make_zip(out, members, password=SET_PASSWORD):
    """zip -e the {name: bytes} members into out."""
    stage = tempfile.mkdtemp(prefix="klass-stage-")
    for name, data in members.items():
        with open(os.path.join(stage, name), "wb") as f:
            f.write(data)
    subprocess.run(["zip", "-q", "-X", "-e", "-P", password, out, *members], cwd=stage, check=True)
    shutil.rmtree(stage)
    return out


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

    def packed(self):
        out = os.path.join(tempfile.mkdtemp(prefix="klass-pack-"), "seed.zip")
        pack_seed(self.path, out, os.path.join(ROOT, "LICENSE-DATA"))
        return out

    def tampered(self, name="SEED.json", password=SET_PASSWORD, with_seed_json=True):
        members = {"bench-4.3.1.db": b"not a database"}
        if with_seed_json:
            members["SEED.json"] = json.dumps({"file": "bench-4.3.1.db", "sha256": "0" * 64}).encode()
        return make_zip(os.path.join(tempfile.mkdtemp(prefix="klass-bad-"), "seed.zip"), members, password)

    def test_pack_seed_is_encrypted_with_canary(self):
        out = self.packed()
        with zipfile.ZipFile(out) as z:
            self.assertEqual(z.comment.decode(), CANARY)
            self.assertTrue(all(i.flag_bits & 1 for i in z.infolist()))
            self.assertEqual(sorted(z.namelist()), ["CANARY.txt", "LICENSE-DATA", "SEED.json", "bench-4.3.1.db"])
            self.assertEqual(json.loads(z.read("SEED.json", pwd=SET_PASSWORD.encode())),
                             {"file": "bench-4.3.1.db", "sha256": sha256(self.path)})

    def test_pack_seed_returns_zip_and_sha256(self):
        out = self.packed()
        self.assertEqual(pack_seed(self.path, out, os.path.join(ROOT, "LICENSE-DATA")),
                         {"zip": out, "sha256": sha256(self.path)})

    def test_ensure_data_from_packed_seed_copies_once(self):
        d = tempfile.mkdtemp(prefix="klass-data-")
        zip_path = self.packed()
        db = ensure_data(d, zip_path)
        self.assertEqual(db, os.path.join(d, "bench.db"))
        self.assertEqual(sha256(db), sha256(self.path))
        store = Store(db)
        store.set_meta("app:test-marker", "kept")
        store.close()
        self.assertEqual(ensure_data(d, zip_path), db)
        store = Store(db)
        try:
            self.assertEqual(store.get_meta("app:test-marker"), "kept")
        finally:
            store.close()
        for name in ("bench.db.tmp", "SEED.json", "CANARY.txt", "LICENSE-DATA", "bench-4.3.1.db"):
            self.assertFalse(os.path.exists(os.path.join(d, name)), name)

    def test_ensure_data_rejects_tampered_packed_seed(self):
        d = tempfile.mkdtemp(prefix="klass-data-")
        with self.assertRaises(SeedError):
            ensure_data(d, self.tampered())
        self.assertEqual(os.listdir(d), [])

    def test_ensure_data_rejects_unreadable_packed_seed(self):
        d = tempfile.mkdtemp(prefix="klass-data-")
        with self.assertRaises(SeedError):
            ensure_data(d, self.tampered(password="another-password"))
        with self.assertRaises(SeedError):
            ensure_data(d, self.tampered(with_seed_json=False))
        self.assertEqual(os.listdir(d), [])

    def test_ensure_data_rejects_corrupt_stream_in_packed_seed(self):
        zip_path = self.packed()
        with zipfile.ZipFile(zip_path) as z:
            info = z.getinfo("bench-4.3.1.db")
        with open(zip_path, "rb") as f:
            raw = bytearray(f.read())
        # local header: 30 bytes + name + extra, then the 12-byte encryption header, then the deflate stream
        start = info.header_offset + 30 + len(info.filename) + int.from_bytes(raw[info.header_offset + 28:info.header_offset + 30], "little") + 12
        mid = start + (info.compress_size - 12) // 2
        for i in range(mid, mid + 64):
            raw[i] ^= 0xFF
        with open(zip_path, "wb") as f:
            f.write(raw)
        d = tempfile.mkdtemp(prefix="klass-data-")
        with self.assertRaises(SeedError):
            ensure_data(d, zip_path)
        self.assertEqual(os.listdir(d), [])

    def test_main_exits_3_on_damaged_seed(self):
        d = tempfile.mkdtemp(prefix="klass-data-")
        env = dict(os.environ, KLASS_ENGINE_TOKEN="t")
        r = subprocess.run([sys.executable, "-m", "klass_app", "--data-dir", d, "--seed", self.tampered()],
                           cwd=ENGINE, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 3)
        self.assertNotIn("ready", r.stdout)
        self.assertTrue(r.stderr.strip())


if __name__ == "__main__":
    unittest.main()
