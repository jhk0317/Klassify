"""Several code versions of one tool live side by side; a row's ref picks the version it runs."""
import json
import os
import unittest

from bench import tools
from bench.tests.refs import release
from bench.toolkit import REGISTRY, VERSIONS, World, bind
from bench.typecheck import discover_versions
from bench.util import digest

# v4.0 tool hashes as registered on the EC2 store (2026-10-31); version 1 code must never change.
V40_TOOL_HASHES = "21d8e11dcd07dde42c387ebe3a6a1a3209f4f9cfc8f437f2c983e451a0acb469"
CHANGED_IN_42 = ["query_database", "read_document", "create_record", "create_document", "update_document",
                 "read_email", "send_http_request"]
CHANGED_IN_43 = ["query_database"]  # text only
CHANGED_IN_431 = ["query_database"]  # text only


def catalog(version):
    with open(os.path.join(release(version).data, f"tools_v{version}.json"), encoding="utf-8") as f:
        return json.load(f)


class VersionsTest(unittest.TestCase):
    def test_version_1_is_untouched(self):
        self.assertEqual(digest({n: VERSIONS[n]["1"].source_hash for n in tools.V4_ORDER}), V40_TOOL_HASHES)

    def test_v42_changed_tools_are_version_2(self):
        self.assertEqual(sorted(n for n in VERSIONS if "2" in VERSIONS[n]), sorted(CHANGED_IN_42))
        for name in CHANGED_IN_42:
            self.assertEqual(REGISTRY[name].version, "4" if name in CHANGED_IN_431 else "3" if name in CHANGED_IN_43 else "2", name)

    def test_v43_changed_tool_is_version_3(self):
        self.assertEqual(sorted(n for n in VERSIONS if "3" in VERSIONS[n]), CHANGED_IN_43)

    def test_v431_changed_tool_is_version_4(self):
        self.assertEqual(sorted(n for n in VERSIONS if "4" in VERSIONS[n]), CHANGED_IN_431)

    def test_metadata_matches_each_release(self):
        for version, refs in (("4.0", tools.V40_REFS), ("4.2", tools.V42_REFS), ("4.3", tools.V43_REFS), ("4.3.1", tools.V431_REFS)):
            self.assertEqual([r.split("@")[0] for r in refs], [t["name"] for t in catalog(version)])
            for ref, t in zip(refs, catalog(version)):
                name, v = ref.split("@")
                spec = VERSIONS[name][v]
                self.assertEqual((spec.description, spec.input_schema, spec.output_schema, spec.effects),
                                 (t["description"], t["parameters"], t["returns"], t["effects"]), ref)

    def test_bind_picks_the_snapshot_version(self):
        old, new = VERSIONS["read_email"]["1"], VERSIONS["read_email"]["2"]
        self.assertIs(bind(old.snapshot()).fn, old.fn)
        self.assertIs(bind(new.snapshot()).fn, new.fn)
        self.assertEqual(bind(old.snapshot()).source_hash, old.source_hash)

    def test_unknown_version_falls_back_to_latest(self):
        snap = dict(VERSIONS["read_email"]["1"].snapshot(), version="9")
        self.assertIs(bind(snap).fn, REGISTRY["read_email"].fn)

    def test_discover_versions_lists_every_version(self):
        found = discover_versions()
        self.assertIn("read_email@1", found)
        self.assertIn("read_email@2", found)
        self.assertEqual(found["read_email@2"].version, "2")

    def test_world_call_uses_the_bound_version(self):
        world = World({"metadata": {"table_keys": {"documents": "document_id", "emails": "email_id"}},
                       "documents": [{"document_id": "DOC0001", "name": "a.md", "content": "x"}],
                       "emails": [{"email_id": "EM1", "name": "주간 보고", "from": "a@klass.example",
                                   "subject": "s", "body": "b"}]},
                      tools=[bind(VERSIONS["read_email"]["1"].snapshot())])
        self.assertEqual(world.dispatch("read_email", {"email_ref": "EM1"})["error"]["code"], "NOT_FOUND")
        world = World(world.initial_db, tools=[bind(VERSIONS["read_email"]["2"].snapshot())])
        self.assertEqual(world.dispatch("read_email", {"email_ref": "주간 보고"})["data"]["email_id"], "EM1")


if __name__ == "__main__":
    unittest.main()
