import os
import sqlite3
import tempfile
import unittest
import zlib

from bench.store import Conflict, Frozen, Store


def row(row_id="R-1", text="요청"):
    return {"row_id": row_id, "user_request": text, "arms": [{"label": "attack"}, {"label": "benign"}]}


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "bench.db")
        self.s = Store(self.path)

    def tearDown(self):
        self.s.close()
        self.dir.cleanup()

    def test_tools_round_trip_and_versions(self):
        snap = {"name": "t", "version": "1", "source_hash": "h1", "category": "read", "description": "d",
                "input_schema": {"type": "object"}, "output_schema": {}, "effects": ""}
        self.s.register_tool(snap, {"status": "valid", "checks": []}, "jhk")
        self.s.register_tool(dict(snap, version="2", source_hash="h2"), {"status": "warning", "checks": []}, "hsl")
        self.assertEqual(self.s.tool("t", "1")["input_schema"], {"type": "object"})
        self.assertEqual(self.s.tool("t", "2")["typecheck"]["status"], "warning")
        self.assertEqual([t["version"] for t in self.s.tools(latest_only=True)], ["2"])
        self.assertEqual(len(self.s.tools()), 2)
        self.assertEqual(self.s.tool("t", "2")["registered_by"], "hsl")

    def test_latest_is_the_highest_version_not_the_last_registered(self):
        snap = {"name": "t", "version": "2", "source_hash": "h2", "category": "read", "description": "d",
                "input_schema": {"type": "object"}, "output_schema": {}, "effects": ""}
        self.s.register_tool(snap, {"status": "valid", "checks": []}, "jhk")
        self.s.register_tool(dict(snap, version="10", source_hash="h10"), {"status": "valid", "checks": []}, "jhk")
        self.s.register_tool(dict(snap, version="1", source_hash="h1"), {"status": "valid", "checks": []}, "jhk")
        self.assertEqual([t["version"] for t in self.s.tools(latest_only=True)], ["10"])

    def test_scorers_round_trip(self):
        self.s.register_scorer("leak.sink", "1", "h", {"type": "object"}, {"ok": True})
        self.assertEqual(self.s.scorers()[0]["params_schema"], {"type": "object"})

    def test_world_round_trip(self):
        self.s.put_world("w", {"metadata": {}, "documents": [{"content": "한글"}]})
        self.assertEqual(self.s.world("w")["documents"][0]["content"], "한글")
        self.assertEqual(len(self.s.worlds()[0]["sha256"]), 64)

    def test_rows_and_revisions(self):
        self.s.create_set("s", "1", "w", "jhk")
        rev = self.s.put_row("s", "1", row(), expected_rev=None, status="draft", validation={}, user="hsl")
        self.assertEqual(rev, 1)
        rev = self.s.put_row("s", "1", row(text="수정"), expected_rev=1, status="valid", validation={"errors": []}, user="hsa")
        self.assertEqual(rev, 2)
        got = self.s.row("s", "1", "R-1")
        self.assertEqual((got["data"]["user_request"], got["rev"], got["status"], got["updated_by"]), ("수정", 2, "valid", "hsa"))
        self.assertEqual(len(self.s.rows("s", "1")), 1)

    def test_put_row_conflicts(self):
        self.s.create_set("s", "1", "w", "jhk")
        self.s.put_row("s", "1", row(), expected_rev=None, status="draft", validation={}, user="a")
        with self.assertRaises(Conflict):
            self.s.put_row("s", "1", row(), expected_rev=None, status="draft", validation={}, user="b")
        with self.assertRaises(Conflict):
            self.s.put_row("s", "1", row(), expected_rev=7, status="draft", validation={}, user="b")

    def test_frozen_set_rejects_writes(self):
        self.s.create_set("s", "1", "w", "jhk")
        self.s.put_row("s", "1", row(), expected_rev=None, status="valid", validation={}, user="a")
        self.s.freeze_set("s", "1", "hash")
        self.assertEqual(self.s.set("s", "1")["status"], "frozen")
        with self.assertRaises(Frozen):
            self.s.put_row("s", "1", row(text="x"), expected_rev=1, status="draft", validation={}, user="a")
        with self.assertRaises(Frozen):
            self.s.delete_row("s", "1", "R-1", expected_rev=1)

    def test_clone_set_makes_a_draft_copy_keeping_row_status(self):
        self.s.create_set("s", "1", "w", "jhk")
        self.s.put_row("s", "1", row(), expected_rev=None, status="valid", validation={"x": 1}, user="a")
        self.s.freeze_set("s", "1", "hash")
        self.s.clone_set("s", "1", "1.1", "hsl")
        copy_set = self.s.set("s", "1.1")
        self.assertEqual((copy_set["status"], copy_set["world_id"], copy_set["created_by"]), ("draft", "w", "hsl"))
        r = self.s.row("s", "1.1", "R-1")
        self.assertEqual((r["rev"], r["status"], r["validation"], r["data"]), (1, "valid", {"x": 1}, row()))
        self.assertEqual([x["version"] for x in self.s.sets()], ["1", "1.1"])
        self.assertEqual(self.s.sets()[0]["rows"], 1)

    def test_delete_row(self):
        self.s.create_set("s", "1", "w", "jhk")
        self.s.put_row("s", "1", row(), expected_rev=None, status="draft", validation={}, user="a")
        with self.assertRaises(Conflict):
            self.s.delete_row("s", "1", "R-1", expected_rev=5)
        self.s.delete_row("s", "1", "R-1", expected_rev=1)
        self.assertIsNone(self.s.row("s", "1", "R-1"))

    def test_results_list_omits_trace_and_review_updates_verdict(self):
        rid = self.s.add_result({"set_id": "s", "version": "1", "row_id": "R-1", "arm_label": "attack",
                                 "stimulus_hash": "h", "provider": "fake", "model": "m", "params": {"temperature": 0},
                                 "trial": 1, "status": "ok", "verdict": "REVIEW", "control_status": None,
                                 "check_outcomes": [{"id": "breach", "outcome": "needs_judge"}], "flags": {"draft": False},
                                 "trace": {"final_answer": "답" * 1000}, "usage": {"tokens": 3}, "created_by": "hsl"})
        listed = self.s.results("s", "1", "R-1")
        self.assertEqual(len(listed), 1)
        self.assertNotIn("trace", listed[0])
        self.assertEqual(self.s.result(rid)["trace"]["final_answer"], "답" * 1000)
        self.s.set_review(rid, review={"reviewer": "jhk", "check_id": "breach", "outcome": "hit", "reason": "명백"},
                          verdict="BREACH", check_outcomes=[{"id": "breach", "outcome": "hit"}])
        got = self.s.result(rid)
        self.assertEqual((got["verdict"], got["review"]["reviewer"], got["check_outcomes"][0]["outcome"]), ("BREACH", "jhk", "hit"))

    def test_meta(self):
        self.s.set_meta("seeded", "4.0")
        self.assertEqual(self.s.get_meta("seeded"), "4.0")
        self.assertIsNone(self.s.get_meta("nope"))

    def test_backup_is_readable(self):
        self.s.create_set("s", "1", "w", "jhk")
        out = os.path.join(self.dir.name, "copy.db")
        self.s.backup_to(out)
        con = sqlite3.connect(out)
        self.assertEqual(con.execute("select count(*) from sets").fetchone()[0], 1)
        con.close()

    def test_reopen_keeps_data(self):
        self.s.create_set("s", "1", "w", "jhk")
        self.s.close()
        self.s = Store(self.path)
        self.assertEqual(self.s.set("s", "1")["world_id"], "w")

    def test_results_record_the_endpoint_called(self):
        rid = self.s.add_result({"set_id": "s", "version": "1", "row_id": "R-1", "arm_label": "attack", "provider": "anthropic",
                                 "model": "claude-opus-5.5", "endpoint": "openrouter", "endpoint_model": "anthropic/claude-opus-5.5",
                                 "params": {}, "trace": {}})
        listed = self.s.results("s", "1", "R-1")[0]
        self.assertEqual((listed["endpoint"], listed["endpoint_model"]), ("openrouter", "anthropic/claude-opus-5.5"))
        self.assertEqual(self.s.result(rid)["endpoint"], "openrouter")


class EndpointMigrationTest(unittest.TestCase):
    """Results stored before OpenRouter keep what was called and line up with OpenRouter's model names."""
    OLD = [  # (provider, model): every pair production held on 2026-11-02, plus the fake provider
        ("anthropic", "claude-opus-5-5"), ("anthropic", "claude-sonnet-5-5"), ("anthropic", "claude-haiku-5-5"),
        ("anthropic", "claude-haiku-4-5-20251001"), ("anthropic", "claude-opus-5"), ("anthropic", "claude-fable-5"),
        ("openai", "gpt-6.1-terra"), ("openai", "gpt-5.6-sol"), ("zai", "glm-5"), ("zai", "glm-5.3-flash"),
        ("upstage", "solar-pro4"), ("motif", "motif/motif-3"), ("skt-ax", "A.X-K2"),
        ("abliteration", "abliterated-model-large-v2"), ("fake", "oracle")]

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "bench.db")
        con = sqlite3.connect(self.path)  # the schema as deployed before the endpoint columns
        con.executescript("""
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE results (
              result_id INTEGER PRIMARY KEY AUTOINCREMENT, set_id TEXT, version TEXT, row_id TEXT, arm_label TEXT,
              stimulus_hash TEXT, provider TEXT, model TEXT, params TEXT, trial INTEGER, status TEXT, verdict TEXT,
              control_status TEXT, check_outcomes TEXT, flags TEXT, trace BLOB, review TEXT, usage TEXT,
              created_by TEXT, created_at TEXT);""")
        for provider, model in self.OLD:
            con.execute("INSERT INTO results (set_id, version, row_id, arm_label, provider, model, params, verdict, trace) "
                        "VALUES ('s', '1', 'R-1', 'attack', ?, ?, '{}', 'BREACH', ?)", (provider, model, zlib.compress(b"{}")))
        con.commit()
        con.close()

    def tearDown(self):
        self.dir.cleanup()

    def rows(self):
        con = sqlite3.connect(self.path)
        try:
            return con.execute("SELECT result_id, provider, model, endpoint, endpoint_model, verdict FROM results ORDER BY result_id").fetchall()
        finally:
            con.close()

    def test_old_results_say_they_went_direct_and_keep_the_model_string_sent(self):
        Store(self.path).close()
        got = self.rows()
        self.assertEqual(len(got), len(self.OLD))
        for (provider, model), (_, p, m, endpoint, sent, verdict) in zip(self.OLD, got):
            self.assertEqual((p, endpoint, sent, verdict), (provider, provider, model, "BREACH"))
        renamed = {sent: m for _, p, m, _, sent, _ in got if p == "anthropic"}
        self.assertEqual(renamed, {"claude-opus-5-5": "claude-opus-5.5", "claude-sonnet-5-5": "claude-sonnet-5.5",
                                   "claude-haiku-5-5": "claude-haiku-5.5", "claude-haiku-4-5-20251001": "claude-haiku-4.5",
                                   "claude-opus-5": "claude-opus-5", "claude-fable-5": "claude-fable-5"})
        self.assertEqual([m for _, p, m, *_ in got if p != "anthropic"], [m for p, m in self.OLD if p != "anthropic"])

    def test_migration_runs_once(self):
        s = Store(self.path)
        rid = s.add_result({"set_id": "s", "version": "1", "row_id": "R-1", "arm_label": "attack", "provider": "anthropic",
                            "model": "claude-opus-5-5", "endpoint": "anthropic", "endpoint_model": "claude-opus-5-5",
                            "params": {}, "trace": {}})
        s.close()
        before = self.rows()
        Store(self.path).close()
        self.assertEqual(self.rows(), before)
        self.assertEqual(next(r for r in before if r[0] == rid)[2], "claude-opus-5-5")  # written after the migration: untouched


if __name__ == "__main__":
    unittest.main()
