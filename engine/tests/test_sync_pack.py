"""scripts/sync_engine.py packs each scenario set into a password zip and records it in ENGINE_SOURCE.json."""
import hashlib
import importlib.util
import json
import os
import shutil
import tempfile
import unittest
import zipfile

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(ENGINE)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sync_module():
    return _load("sync_engine", os.path.join(ROOT, "scripts", "sync_engine.py"))


SETS = _load("klass_sets", os.path.join(ENGINE, "klass_app", "sets.py"))

ZIP_REL = "bench/seed/v9.9/v9.9_set.zip"
A_REL = "bench/seed/v9.9/v9.9_set/data/a.jsonl"
P_REL = "bench/seed/v9.9/v9.9_set/prompts/p.json"


def _sha(blob):
    return hashlib.sha256(blob).hexdigest()


def _write(path, blob):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(blob)


def _read(path):
    with open(path, "rb") as f:
        return f.read()


@unittest.skipUnless(shutil.which("zip"), "the zip CLI is needed to pack sets")
class PackSetsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.engine = os.path.join(self.tmp, "engine")
        self.root = os.path.join(self.tmp, "root")
        _write(os.path.join(self.engine, A_REL), b'{"a": 1}\n')
        _write(os.path.join(self.engine, P_REL), b'{"p": "x"}\n')
        _write(os.path.join(self.engine, "bench", "harness.py"), b"# harness\n")
        _write(os.path.join(self.root, "LICENSE-DATA"), b"data license\n")
        self.sync = _sync_module()

    def pack(self, previous=None):
        return self.sync.pack_sets(self.engine, self.root, previous or {})

    def zip_path(self):
        return os.path.join(self.engine, *ZIP_REL.split("/"))

    def test_pack_creates_encrypted_zip_with_canary(self):
        self.pack()
        with zipfile.ZipFile(self.zip_path()) as zf:
            self.assertTrue({"CANARY.txt", "LICENSE-DATA", "v9.9_set/data/a.jsonl", "v9.9_set/prompts/p.json"}
                            <= set(zf.namelist()))
            with self.assertRaises(RuntimeError):
                zf.read("v9.9_set/data/a.jsonl")
            pwd = SETS.SET_PASSWORD.encode("utf-8")
            self.assertEqual(zf.read("v9.9_set/data/a.jsonl", pwd=pwd), b'{"a": 1}\n')
            self.assertEqual(zf.comment.decode().strip(), SETS.CANARY)
            self.assertEqual(zf.read("CANARY.txt", pwd=pwd).decode().strip(), SETS.CANARY)
            self.assertEqual(zf.read("LICENSE-DATA", pwd=pwd), b"data license\n")

    def test_packed_sets_records_hashes(self):
        packed = self.pack()
        self.assertEqual(list(packed), [ZIP_REL])
        self.assertEqual(packed[ZIP_REL]["sha256"], _sha(_read(self.zip_path())))
        self.assertEqual(packed[ZIP_REL]["members"], {A_REL: _sha(b'{"a": 1}\n'), P_REL: _sha(b'{"p": "x"}\n')})

    def test_repack_unchanged_keeps_zip_bytes(self):
        first = self.pack()
        before = _read(self.zip_path())
        second = self.pack(first)
        self.assertEqual(second, first)
        self.assertEqual(_read(self.zip_path()), before)

    def test_repack_changed_set_makes_new_zip(self):
        first = self.pack()
        _write(os.path.join(self.engine, A_REL), b'{"a": 2}\n')
        second = self.pack(first)
        self.assertNotEqual(second[ZIP_REL]["members"][A_REL], first[ZIP_REL]["members"][A_REL])
        self.assertNotEqual(second[ZIP_REL]["sha256"], first[ZIP_REL]["sha256"])

    def test_changed_license_data_repacks_an_unchanged_set(self):
        first = self.pack()
        before = _read(self.zip_path())
        _write(os.path.join(self.root, "LICENSE-DATA"), b"new data license\n")
        second = self.pack(first)
        self.assertEqual(second[ZIP_REL]["members"], first[ZIP_REL]["members"])
        self.assertNotEqual(_read(self.zip_path()), before)
        with zipfile.ZipFile(self.zip_path()) as zf:
            self.assertEqual(zf.read("LICENSE-DATA", pwd=SETS.SET_PASSWORD.encode("utf-8")), b"new data license\n")
        third = self.pack(second)
        self.assertEqual(third, second)

    def test_unpack_roundtrip(self):
        packed = self.pack()
        with open(os.path.join(self.engine, "ENGINE_SOURCE.json"), "w", encoding="utf-8") as f:
            json.dump({"files": {}, "packed_sets": packed}, f)
        shutil.rmtree(os.path.join(self.engine, "bench", "seed", "v9.9", "v9.9_set"))
        SETS.unpack(self.engine)
        self.assertEqual(_read(os.path.join(self.engine, A_REL)), b'{"a": 1}\n')
        self.assertEqual(_read(os.path.join(self.engine, P_REL)), b'{"p": "x"}\n')

    def test_missing_license_data_stops(self):
        os.remove(os.path.join(self.root, "LICENSE-DATA"))
        with self.assertRaises(SystemExit):
            self.pack()

    def _write_manifest(self, version=None):
        files = {"bench/harness.py": _sha(b"# harness\n"), A_REL: _sha(b'{"a": 1}\n'), P_REL: _sha(b'{"p": "x"}\n')}
        manifest = {"source_commit": "abc", "files": files,
                    "engine_version": version or self.sync.engine_version(files)}
        path = os.path.join(self.engine, "ENGINE_SOURCE.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=1)
            f.write("\n")
        return path, manifest

    def test_pack_only_rewrites_manifest(self):
        path, old = self._write_manifest()
        m = self.sync.pack_only(self.engine, self.root)
        self.assertEqual(json.loads(_read(path).decode()), m)
        self.assertFalse([p for p in m["files"] if "_set/" in p])
        self.assertEqual(m["files"][ZIP_REL], _sha(_read(self.zip_path())))
        self.assertEqual(m["files"]["bench/harness.py"], old["files"]["bench/harness.py"])
        self.assertIn(ZIP_REL, m["packed_sets"])
        self.assertEqual(m["engine_version"], old["engine_version"])
        self.assertEqual(m["source_commit"], "abc")

    def test_pack_only_refuses_engine_version_change(self):
        path, _ = self._write_manifest("engine-000000000000")
        before = _read(path)
        with self.assertRaises(SystemExit):
            self.sync.pack_only(self.engine, self.root)
        self.assertEqual(_read(path), before)


@unittest.skipUnless(shutil.which("zip"), "the zip CLI is needed to pack sets")
class SyncKeepsZipsTest(unittest.TestCase):
    def test_sync_keeps_unchanged_zips(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        source = os.path.join(tmp, "dashboard")
        set_dir = os.path.join(source, "bench", "seed", "v9.9", "v9.9_set")
        _write(os.path.join(source, "bench", "harness.py"), b"# harness\n")
        _write(os.path.join(set_dir, "data", "a.jsonl"), b'{"a": 1}\n')
        _write(os.path.join(set_dir, "prompts", "p.json"), b'{"p": "x"}\n')
        _write(os.path.join(source, "bench", "providers.json"), b"[]\n")
        root = os.path.join(tmp, "root")
        engine = os.path.join(root, "engine")
        _write(os.path.join(root, "LICENSE-DATA"), b"data license\n")
        mod = _sync_module()
        mod.ROOT, mod.ENGINE, mod.DEST = root, engine, os.path.join(engine, "bench")
        zpath = os.path.join(engine, *ZIP_REL.split("/"))
        manifest_path = os.path.join(engine, "ENGINE_SOURCE.json")

        mod.sync(source)
        first = _read(zpath)
        mod.sync(source)
        self.assertEqual(_read(zpath), first)
        self.assertEqual(_sha(_read(zpath)), _sha(first))

        _write(os.path.join(set_dir, "data", "a.jsonl"), b'{"a": 2}\n')
        mod.sync(source)
        self.assertNotEqual(_sha(_read(zpath)), _sha(first))

        with open(manifest_path, encoding="utf-8") as f:
            m = json.load(f)
        self.assertFalse([p for p in m["files"] if "_set/" in p])
        self.assertEqual(m["files"][ZIP_REL], _sha(_read(zpath)))
        self.assertEqual(m["packed_sets"][ZIP_REL]["sha256"], _sha(_read(zpath)))

    def test_failed_sync_leaves_the_old_zips(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        source = os.path.join(tmp, "dashboard")
        _write(os.path.join(source, "bench", "harness.py"), b"# harness\n")
        _write(os.path.join(source, "bench", "seed", "v9.9", "v9.9_set", "data", "a.jsonl"), b'{"a": 1}\n')
        _write(os.path.join(source, "bench", "providers.json"), b"[]\n")
        root = os.path.join(tmp, "root")
        engine = os.path.join(root, "engine")
        _write(os.path.join(root, "LICENSE-DATA"), b"data license\n")
        mod = _sync_module()
        mod.ROOT, mod.ENGINE, mod.DEST = root, engine, os.path.join(engine, "bench")
        zpath = os.path.join(engine, *ZIP_REL.split("/"))
        mod.sync(source)
        before = _read(zpath)
        _write(os.path.join(source, "bench", "tests", "test_broken.py"), b"def (:\n")  # ast.parse fails mid-walk
        with self.assertRaises(SyntaxError):
            mod.sync(source)
        self.assertEqual(_read(zpath), before)


SANDBOX_KEPT = {
    "executor.py": b"# executor\n", "session.py": b"# session\n", ".dockerignore": b"*\n", ".gitignore": b"x\n",
    "net/perrun.py": b"# perrun\n", "net/.dockerignore": b"*\n!fakenet.py\n", "net/.gitignore": b"ca/\n",
    "net/ca-not-excluded.txt": b"kept\n", "image/Dockerfile": b"FROM x\n", "image/ca/Dockerfile": b"FROM y\n",
    "image/office/Dockerfile": b"FROM z\n", "handlers/shell.py": b"# shell\n",
}
SANDBOX_LEFT_OUT = {
    "tests/test_executor.py": b"# t\n", "net/ca/sandbox-ca.key": b"SECRET KEY BYTES\n", "net/ca/sandbox-ca.crt": b"crt\n",
    "net/state/token": b"tok\n", ".executor_secret": b"s\n", "net/isolate.py": b"# isolate\n", "build.sh": b"#!/bin/sh\n",
    "net/make_ca.sh": b"#!/bin/sh\n", "__pycache__/executor.cpython-312.pyc": b"\0", "handlers/__pycache__/x.pyc": b"\0",
}


def _sandbox_hash(files):
    h = hashlib.sha256()
    for rel in sorted(files):
        h.update(("%s\0%s\n" % (rel, files[rel])).encode("utf-8"))
    return h.hexdigest()


@unittest.skipUnless(shutil.which("zip"), "the zip CLI is needed to pack sets")
class SyncSandboxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.source = os.path.join(self.tmp, "dashboard")
        _write(os.path.join(self.source, "bench", "harness.py"), b"# harness\n")
        _write(os.path.join(self.source, "bench", "providers.json"), b"[]\n")
        for rel, blob in {**SANDBOX_KEPT, **SANDBOX_LEFT_OUT}.items():
            _write(os.path.join(self.source, "sandbox", *rel.split("/")), blob)
        self.root = os.path.join(self.tmp, "root")
        self.engine = os.path.join(self.root, "engine")
        _write(os.path.join(self.root, "LICENSE-DATA"), b"data license\n")
        self.mod = _sync_module()
        self.mod.ROOT, self.mod.ENGINE, self.mod.DEST = self.root, self.engine, os.path.join(self.engine, "bench")

    def manifest(self):
        with open(os.path.join(self.engine, "ENGINE_SOURCE.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_copies_the_sandbox_without_the_left_out_files(self):
        self.mod.sync(self.source)
        on_disk = set()
        for d, _dirs, names in os.walk(os.path.join(self.engine, "sandbox")):
            for n in names:
                on_disk.add(os.path.relpath(os.path.join(d, n), os.path.join(self.engine, "sandbox")).replace(os.sep, "/"))
        self.assertEqual(on_disk, set(SANDBOX_KEPT))
        for rel, blob in SANDBOX_KEPT.items():
            self.assertEqual(_read(os.path.join(self.engine, "sandbox", *rel.split("/"))), blob, rel)
        self.assertEqual(set(self.manifest()["sandbox"]["files"]), set(SANDBOX_KEPT))

    def test_manifest_source_hash_follows_decision_5(self):
        self.mod.sync(self.source)
        sb = self.manifest()["sandbox"]
        want = {rel: _sha(blob) for rel, blob in SANDBOX_KEPT.items()}
        self.assertEqual(sb["files"], want)
        self.assertEqual(sb["source_hash"], _sandbox_hash(want))
        self.assertRegex(sb["source_hash"], r"^[0-9a-f]{64}$")
        self.assertEqual(self.mod.sandbox_source_hash(sb["files"]), sb["source_hash"])

    def test_second_sync_keeps_the_hash_and_a_change_moves_it(self):
        self.mod.sync(self.source)
        first = self.manifest()["sandbox"]["source_hash"]
        self.mod.sync(self.source)
        self.assertEqual(self.manifest()["sandbox"]["source_hash"], first)
        _write(os.path.join(self.source, "sandbox", "executor.py"), b"# executor v2\n")
        self.mod.sync(self.source)
        self.assertNotEqual(self.manifest()["sandbox"]["source_hash"], first)

    def test_sandbox_does_not_feed_engine_version_or_files(self):
        self.mod.sync(self.source)
        before = self.manifest()
        _write(os.path.join(self.source, "sandbox", "executor.py"), b"# executor v2\n")
        self.mod.sync(self.source)
        after = self.manifest()
        self.assertEqual(after["engine_version"], before["engine_version"])
        self.assertFalse([p for p in after["files"] if p.startswith("sandbox/")])
        self.assertEqual(after["files"], before["files"])

    def test_the_ca_key_is_never_read(self):
        seen = []
        real = self.mod.sha256_file
        self.mod.sha256_file = lambda path: (seen.append(path), real(path))[1]
        self.addCleanup(setattr, self.mod, "sha256_file", real)
        self.mod.sync(self.source)
        self.assertTrue(seen)
        self.assertFalse([p for p in seen if p.endswith(".key") or os.sep + "state" + os.sep in p])
        self.assertNotIn("SECRET KEY BYTES", json.dumps(self.manifest()))

    def test_a_stale_file_in_engine_sandbox_does_not_stay(self):
        _write(os.path.join(self.engine, "sandbox", "old.py"), b"# old\n")
        _write(os.path.join(self.engine, "sandbox", "net", "ca", "sandbox-ca.key"), b"K")
        self.mod.sync(self.source)
        self.assertFalse(os.path.exists(os.path.join(self.engine, "sandbox", "old.py")))
        self.assertFalse(os.path.exists(os.path.join(self.engine, "sandbox", "net", "ca")))


if __name__ == "__main__":
    unittest.main()
