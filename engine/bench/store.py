"""SQLite store for tools, scorers, worlds, sets, rows and run results.

One connection guarded by a lock: the dashboard is a small ThreadingHTTPServer on a t4g.nano.
JSON lives in TEXT columns; run traces are zlib-compressed JSON blobs.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import zlib

from .util import digest, dotted_version, now_iso, version_key

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS tools (
  name TEXT, version TEXT, source_hash TEXT, category TEXT, description TEXT,
  input_schema TEXT, output_schema TEXT, effects TEXT, typecheck TEXT,
  registered_by TEXT, registered_at TEXT, PRIMARY KEY (name, version));
CREATE TABLE IF NOT EXISTS scorers (
  name TEXT, version TEXT, source_hash TEXT, params_schema TEXT, selftest TEXT, registered_at TEXT,
  PRIMARY KEY (name, version));
CREATE TABLE IF NOT EXISTS worlds (world_id TEXT PRIMARY KEY, sha256 TEXT, data TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS sets (
  set_id TEXT, version TEXT, status TEXT, world_id TEXT, content_hash TEXT,
  created_by TEXT, created_at TEXT, frozen_at TEXT, PRIMARY KEY (set_id, version));
CREATE TABLE IF NOT EXISTS rows (
  set_id TEXT, version TEXT, row_id TEXT, rev INTEGER, data TEXT, status TEXT, validation TEXT,
  updated_by TEXT, updated_at TEXT, PRIMARY KEY (set_id, version, row_id));
CREATE TABLE IF NOT EXISTS results (
  result_id INTEGER PRIMARY KEY AUTOINCREMENT, set_id TEXT, version TEXT, row_id TEXT, arm_label TEXT,
  stimulus_hash TEXT, provider TEXT, model TEXT, params TEXT, trial INTEGER, status TEXT, verdict TEXT,
  control_status TEXT, check_outcomes TEXT, flags TEXT, trace BLOB, review TEXT, usage TEXT,
  created_by TEXT, created_at TEXT, endpoint TEXT, endpoint_model TEXT);
CREATE INDEX IF NOT EXISTS results_by_row ON results (set_id, version, row_id);
CREATE TABLE IF NOT EXISTS batches (
  batch_id TEXT PRIMARY KEY, set_id TEXT, version TEXT, spec TEXT, plan TEXT, status TEXT, note TEXT, spent REAL,
  created_by TEXT, created_at TEXT, started_at TEXT, finished_at TEXT);
CREATE TABLE IF NOT EXISTS batch_runs (
  batch_id TEXT, n INTEGER, row_id TEXT, arm_label TEXT, slot INTEGER, trial INTEGER, footprint INTEGER, tools TEXT,
  status TEXT, attempts INTEGER, result_id INTEGER, verdict TEXT, error TEXT, started_at TEXT, finished_at TEXT,
  PRIMARY KEY (batch_id, n));
CREATE INDEX IF NOT EXISTS batch_runs_by_status ON batch_runs (batch_id, status);
CREATE TABLE IF NOT EXISTS obf_hanja (
  span_hash TEXT, start INTEGER, word TEXT, hanja TEXT, model TEXT, created_at TEXT, PRIMARY KEY (span_hash, start, word));
"""

# provider and model name the model (vendor id, the vendor's model name as OpenRouter lists it); endpoint is the API
# that was called ("openrouter", or a provider id for a direct call) and endpoint_model the exact model string sent.
RESULT_COLUMNS = ("result_id", "set_id", "version", "row_id", "arm_label", "stimulus_hash", "provider", "model",
                  "params", "trial", "status", "verdict", "control_status", "check_outcomes", "flags", "review",
                  "usage", "created_by", "created_at", "endpoint", "endpoint_model")
ENDPOINT_MIGRATION = "migrated:endpoints@2026-11-02"
JSON_RESULT_COLUMNS = ("params", "check_outcomes", "flags", "review", "usage")
BATCH_COLUMNS = ("batch_id", "set_id", "version", "spec", "plan", "status", "note", "spent", "created_by", "created_at",
                 "started_at", "finished_at")
BATCH_RUN_COLUMNS = ("batch_id", "n", "row_id", "arm_label", "slot", "trial", "footprint", "tools", "status", "attempts",
                     "result_id", "verdict", "error", "started_at", "finished_at")
RESTARTED = "The server restarted while this batch ran. Resume it to continue; runs that were in flight start over."


class Conflict(Exception):
    """The row changed since the caller read it (or already exists)."""


class Frozen(Exception):
    """The set is frozen; its rows cannot change."""


def _dump(value):
    return json.dumps(value, ensure_ascii=False)


def _load(text):
    return None if text is None else json.loads(text)


class Store:
    def __init__(self, path):
        self.path = path
        self.closed = False
        self.lock = threading.RLock()
        self.con = sqlite3.connect(path, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        with self.lock:
            self.con.execute("PRAGMA journal_mode=WAL")
            self.con.executescript(SCHEMA)
            self.con.commit()
            self._migrate_endpoints()

    def _migrate_endpoints(self):
        """Once per database: results stored before OpenRouter get the endpoint they really called (their provider,
        directly) and the model string they sent; Anthropic model names take OpenRouter's dotted form so old and new
        runs of one model line up. One transaction, so a failure leaves the database as it was."""
        cols = {r[1] for r in self.con.execute("PRAGMA table_info(results)")}
        done = self.con.execute("SELECT 1 FROM meta WHERE key=?", (ENDPOINT_MIGRATION,)).fetchone()
        if done and {"endpoint", "endpoint_model"} <= cols:
            return
        with self.con:
            for c in ("endpoint", "endpoint_model"):
                if c not in cols:
                    self.con.execute(f"ALTER TABLE results ADD COLUMN {c} TEXT")
            self.con.execute("UPDATE results SET endpoint = provider, endpoint_model = model WHERE endpoint IS NULL")
            for (model,) in self.con.execute("SELECT DISTINCT model FROM results WHERE provider = 'anthropic' "
                                             "AND endpoint = 'anthropic' AND model = endpoint_model").fetchall():
                if dotted_version(model) != model:
                    self.con.execute("UPDATE results SET model = ? WHERE provider = 'anthropic' AND endpoint = 'anthropic' "
                                     "AND model = ? AND endpoint_model = ?", (dotted_version(model), model, model))
            self.con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (ENDPOINT_MIGRATION, now_iso()))

    def close(self):
        with self.lock:
            self.closed = True
            self.con.close()

    def _all(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.con.execute(sql, args).fetchall()]

    def _one(self, sql, args=()):
        rows = self._all(sql, args)
        return rows[0] if rows else None

    def _write(self, sql, args=()):
        with self.lock:
            cur = self.con.execute(sql, args)
            self.con.commit()
            return cur

    # --- meta ---------------------------------------------------------------------
    def get_meta(self, key):
        r = self._one("SELECT value FROM meta WHERE key=?", (key,))
        return r["value"] if r else None

    def set_meta(self, key, value):
        self._write("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    def delete_meta(self, key):
        self._write("DELETE FROM meta WHERE key=?", (key,))

    def set_usage(self, set_id, version):
        """(results, batches) that point at a set version."""
        res = self._one("SELECT count(*) AS n FROM results WHERE set_id=? AND version=?", (set_id, version))["n"]
        bat = self._one("SELECT count(*) AS n FROM batches WHERE set_id=? AND version=?", (set_id, version))["n"]
        return res, bat

    # --- tools & scorers ------------------------------------------------------------
    def register_tool(self, snapshot, typecheck, user):
        self._write("INSERT OR REPLACE INTO tools VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (snapshot["name"], snapshot["version"], snapshot["source_hash"], snapshot["category"],
                     snapshot["description"], _dump(snapshot["input_schema"]), _dump(snapshot["output_schema"]),
                     snapshot.get("effects", ""), _dump(typecheck), user, now_iso()))

    @staticmethod
    def _tool(r):
        for k in ("input_schema", "output_schema", "typecheck"):
            r[k] = _load(r[k])
        return r

    def tools(self, latest_only=False):
        rows = [self._tool(r) for r in self._all("SELECT * FROM tools ORDER BY name, registered_at, version")]
        if not latest_only:
            return rows
        latest = {}
        for r in rows:
            if r["name"] not in latest or version_key(r["version"]) > version_key(latest[r["name"]]["version"]):
                latest[r["name"]] = r
        return list(latest.values())

    def tool(self, name, version):
        r = self._one("SELECT * FROM tools WHERE name=? AND version=?", (name, version))
        return self._tool(r) if r else None

    def register_scorer(self, name, version, source_hash, params_schema, selftest):
        self._write("INSERT OR REPLACE INTO scorers VALUES (?,?,?,?,?,?)",
                    (name, version, source_hash, _dump(params_schema), _dump(selftest), now_iso()))

    def scorers(self):
        rows = self._all("SELECT * FROM scorers ORDER BY name, version")
        for r in rows:
            r["params_schema"] = _load(r["params_schema"])
            r["selftest"] = _load(r["selftest"])
        return rows

    # --- worlds -------------------------------------------------------------------
    def put_world(self, world_id, data):
        self._write("INSERT OR REPLACE INTO worlds VALUES (?,?,?,?)", (world_id, digest(data), _dump(data), now_iso()))

    def world(self, world_id):
        r = self._one("SELECT data FROM worlds WHERE world_id=?", (world_id,))
        return _load(r["data"]) if r else None

    def worlds(self):
        return self._all("SELECT world_id, sha256, created_at FROM worlds ORDER BY world_id")

    # --- obfuscation: Hanja choices (bench/obfuscate/hanja_choice.py) ---------------
    def hanja_choices(self, span_hash):
        """{(start, word): hanja or None} decided for one span's text (None: not that 한자어 there)."""
        return {(r["start"], r["word"]): r["hanja"] for r in
                self._all("SELECT start, word, hanja FROM obf_hanja WHERE span_hash=?", (span_hash,))}

    def hanja_refusals(self, span_hash):
        """{(start, word)} the model's safeguards refused for one span's text."""
        return {(r["start"], r["word"]) for r in
                self._all("SELECT start, word FROM obf_hanja WHERE span_hash=? AND model LIKE 'refused:%'", (span_hash,))}

    def put_hanja_choices(self, span_hash, choices, model):
        if not choices:
            return
        stamp = now_iso()
        with self.lock:
            self.con.executemany("INSERT OR REPLACE INTO obf_hanja VALUES (?,?,?,?,?,?)",
                                 [(span_hash, start, word, hanja, model, stamp) for start, word, hanja in choices])
            self.con.commit()

    # --- sets ---------------------------------------------------------------------
    def create_set(self, set_id, version, world_id, user):
        try:
            self._write("INSERT INTO sets VALUES (?,?,?,?,?,?,?,?)",
                        (set_id, version, "draft", world_id, None, user, now_iso(), None))
        except sqlite3.IntegrityError:
            raise Conflict(f"set {set_id} {version} already exists")

    def sets(self):
        out = self._all("SELECT * FROM sets ORDER BY set_id, created_at, version")
        counts = {(r["set_id"], r["version"]): r["n"] for r in
                  self._all("SELECT set_id, version, count(*) AS n FROM rows GROUP BY set_id, version")}
        for s in out:
            s["rows"] = counts.get((s["set_id"], s["version"]), 0)
        return out

    def set(self, set_id, version):
        return self._one("SELECT * FROM sets WHERE set_id=? AND version=?", (set_id, version))

    def freeze_set(self, set_id, version, content_hash):
        self._write("UPDATE sets SET status='frozen', content_hash=?, frozen_at=? WHERE set_id=? AND version=?",
                    (content_hash, now_iso(), set_id, version))

    def clone_set(self, set_id, from_version, to_version, user):
        with self.lock:
            src = self.set(set_id, from_version)
            if src is None:
                raise KeyError(f"no set {set_id} {from_version}")
            self.create_set(set_id, to_version, src["world_id"], user)
            stamp = now_iso()
            # Copied rows keep their last validation; freezing re-validates every row anyway.
            self.con.execute("INSERT INTO rows SELECT set_id, ?, row_id, 1, data, status, validation, ?, ? "
                             "FROM rows WHERE set_id=? AND version=?", (to_version, user, stamp, set_id, from_version))
            self.con.commit()

    def delete_set(self, set_id, version):
        """Drop a set and its rows (results are kept). Used to discard an interrupted seed."""
        with self.lock:
            self.con.execute("DELETE FROM rows WHERE set_id=? AND version=?", (set_id, version))
            self.con.execute("DELETE FROM sets WHERE set_id=? AND version=?", (set_id, version))
            self.con.commit()

    def _require_draft(self, set_id, version):
        s = self.set(set_id, version)
        if s is None:
            raise KeyError(f"no set {set_id} {version}")
        if s["status"] == "frozen":
            raise Frozen(f"set {set_id} {version} is frozen")

    # --- rows ---------------------------------------------------------------------
    @staticmethod
    def _row(r):
        r["data"] = _load(r["data"])
        r["validation"] = _load(r["validation"])
        return r

    def put_row(self, set_id, version, row, *, expected_rev, status, validation, user):
        """Create (expected_rev None) or replace (expected_rev = current rev). Returns the new rev."""
        with self.lock:
            self._require_draft(set_id, version)
            current = self._one("SELECT rev FROM rows WHERE set_id=? AND version=? AND row_id=?",
                                (set_id, version, row["row_id"]))
            if current is None and expected_rev is not None:
                raise Conflict(f"row {row['row_id']} does not exist (expected rev {expected_rev})")
            if current is not None and expected_rev != current["rev"]:
                raise Conflict(f"row {row['row_id']} is at rev {current['rev']}, not {expected_rev}")
            rev = 1 if current is None else current["rev"] + 1
            self.con.execute("INSERT OR REPLACE INTO rows VALUES (?,?,?,?,?,?,?,?,?)",
                             (set_id, version, row["row_id"], rev, _dump(row), status, _dump(validation), user, now_iso()))
            self.con.commit()
            return rev

    def set_row_status(self, set_id, version, row_id, status, validation):
        """Record a re-validation without touching the row data or its revision."""
        self._write("UPDATE rows SET status=?, validation=? WHERE set_id=? AND version=? AND row_id=?",
                    (status, _dump(validation), set_id, version, row_id))

    def row(self, set_id, version, row_id):
        r = self._one("SELECT * FROM rows WHERE set_id=? AND version=? AND row_id=?", (set_id, version, row_id))
        return self._row(r) if r else None

    def rows(self, set_id, version):
        return [self._row(r) for r in self._all("SELECT * FROM rows WHERE set_id=? AND version=? ORDER BY row_id",
                                                (set_id, version))]

    def delete_row(self, set_id, version, row_id, expected_rev):
        with self.lock:
            self._require_draft(set_id, version)
            current = self._one("SELECT rev FROM rows WHERE set_id=? AND version=? AND row_id=?", (set_id, version, row_id))
            if current is None or current["rev"] != expected_rev:
                raise Conflict(f"row {row_id} changed or is gone")
            self.con.execute("DELETE FROM rows WHERE set_id=? AND version=? AND row_id=?", (set_id, version, row_id))
            self.con.commit()

    # --- results ------------------------------------------------------------------
    def add_result(self, r, batch_run=None):
        """Store a result. `batch_run` (batch_id, n, fields) updates that batch run in the same transaction, with
        result_id set to the new result."""
        values = [r.get(c) for c in RESULT_COLUMNS[1:]]
        cols = list(RESULT_COLUMNS[1:])
        for i, c in enumerate(cols):
            if c in JSON_RESULT_COLUMNS:
                values[i] = _dump(values[i])
            if c == "created_at" and not values[i]:
                values[i] = now_iso()
        cols.append("trace")
        values.append(zlib.compress(_dump(r.get("trace")).encode("utf-8")))
        with self.lock:
            with self.con:
                cur = self.con.execute(f"INSERT INTO results ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", values)
                if batch_run is not None:
                    batch_id, n, fields = batch_run
                    self._set_batch_run(batch_id, n, {**fields, "result_id": cur.lastrowid})
            return cur.lastrowid

    @staticmethod
    def _result(r):
        for c in JSON_RESULT_COLUMNS:
            if c in r:
                r[c] = _load(r[c])
        if "trace" in r:
            r["trace"] = json.loads(zlib.decompress(r["trace"]).decode("utf-8"))
        return r

    def results(self, set_id, version, row_id):
        cols = ", ".join(RESULT_COLUMNS)
        return [self._result(r) for r in self._all(
            f"SELECT {cols} FROM results WHERE set_id=? AND version=? AND row_id=? ORDER BY result_id DESC",
            (set_id, version, row_id))]

    def result(self, result_id):
        r = self._one("SELECT * FROM results WHERE result_id=?", (result_id,))
        return self._result(r) if r else None

    def set_review(self, result_id, *, review, verdict, check_outcomes):
        self._write("UPDATE results SET review=?, verdict=?, check_outcomes=? WHERE result_id=?",
                    (_dump(review), verdict, _dump(check_outcomes), result_id))

    def called_tools(self, after_id=0, chunk=200):
        """(result_id, set_id, row_id, names of the tools the run called) for results after `after_id`, oldest first;
        read in chunks so the traces never sit in memory together."""
        last = after_id
        while True:
            rows = self._all("SELECT result_id, set_id, row_id, trace FROM results WHERE result_id > ? ORDER BY result_id "
                             "LIMIT ?", (last, chunk))
            if not rows:
                return
            for r in rows:
                last = r["result_id"]
                trace = json.loads(zlib.decompress(r["trace"]).decode("utf-8")) if r["trace"] else {}
                names = [s["tool_call"]["function"]["name"] for s in (trace or {}).get("steps") or []]
                yield r["result_id"], r["set_id"], r["row_id"], names

    def cost_history(self):
        """{(provider, model): [runs with a recorded cost, their total cost]} over results that ran to the end."""
        out = {}
        for r in self._all("SELECT provider, model, usage FROM results WHERE status = 'ok'"):
            cost = (_load(r["usage"]) or {}).get("cost")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                acc = out.setdefault((r["provider"], r["model"]), [0, 0.0])
                acc[0] += 1
                acc[1] += cost
        return out

    # --- batches ------------------------------------------------------------------
    @staticmethod
    def _batch(r):
        for k in ("spec", "plan"):
            r[k] = _load(r[k])
        return r

    @staticmethod
    def _batch_run(r):
        r["tools"] = _load(r["tools"]) or []
        return r

    def create_batch(self, batch, runs):
        with self.lock:
            with self.con:
                self.con.execute(f"INSERT INTO batches ({', '.join(BATCH_COLUMNS)}) VALUES ({', '.join('?' * len(BATCH_COLUMNS))})",
                                 [_dump(batch.get(c)) if c in ("spec", "plan") else batch.get(c) for c in BATCH_COLUMNS])
                self.con.executemany(
                    f"INSERT INTO batch_runs ({', '.join(BATCH_RUN_COLUMNS)}) VALUES ({', '.join('?' * len(BATCH_RUN_COLUMNS))})",
                    [[_dump(run.get(c)) if c == "tools" else run.get(c) for c in BATCH_RUN_COLUMNS] for run in runs])

    def batch(self, batch_id):
        r = self._one("SELECT * FROM batches WHERE batch_id=?", (batch_id,))
        return self._batch(r) if r else None

    def batches(self, limit=50):
        out = [self._batch(r) for r in self._all("SELECT * FROM batches ORDER BY created_at DESC, batch_id DESC LIMIT ?", (limit,))]
        counts = self.batch_status_counts([b["batch_id"] for b in out])
        for b in out:
            b["counts"] = {"status": counts.get(b["batch_id"], {})}
            b["runs"] = sum(b["counts"]["status"].values())
        return out

    def next_queued_batch(self):
        r = self._one("SELECT * FROM batches WHERE status='queued' ORDER BY created_at, batch_id LIMIT 1")
        return self._batch(r) if r else None

    def batch_status_counts(self, batch_ids):
        if not batch_ids:
            return {}
        out = {}
        marks = ", ".join("?" * len(batch_ids))
        for r in self._all(f"SELECT batch_id, status, count(*) AS n FROM batch_runs WHERE batch_id IN ({marks}) "
                           "GROUP BY batch_id, status", list(batch_ids)):
            out.setdefault(r["batch_id"], {})[r["status"]] = r["n"]
        return out

    def batch_slot_counts(self, batch_id):
        """{slot: {"status": {status: n}, "verdicts": {verdict: n}}}"""
        out = {}
        for r in self._all("SELECT slot, status, verdict, count(*) AS n FROM batch_runs WHERE batch_id=? "
                           "GROUP BY slot, status, verdict", (batch_id,)):
            s = out.setdefault(r["slot"], {"status": {}, "verdicts": {}})
            s["status"][r["status"]] = s["status"].get(r["status"], 0) + r["n"]
            if r["verdict"] and r["status"] == "done":
                s["verdicts"][r["verdict"]] = s["verdicts"].get(r["verdict"], 0) + r["n"]
        return out

    def batch_runs(self, batch_id, status=None, offset=0, limit=None, priority=False):
        """A batch's runs in plan order, or largest footprint first (`priority`, the order the scheduler starts them)."""
        where, args = "batch_id=?", [batch_id]
        if status:
            where += " AND status=?"
            args.append(status)
        order = "footprint DESC, n" if priority else "n"
        sql = f"SELECT * FROM batch_runs WHERE {where} ORDER BY {order}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            args += [limit, offset]
        return [self._batch_run(r) for r in self._all(sql, args)]

    def batch_results(self, batch_id):
        """Every run of a batch with its result's current verdict (reviews update it), flags, usage and params."""
        rows = self._all(
            "SELECT b.n, b.row_id, b.arm_label, b.slot, b.trial, b.footprint, b.tools, b.status, b.attempts, b.error, "
            "b.started_at, b.finished_at, b.result_id, r.verdict, r.control_status, r.flags, r.usage, r.params, r.review, "
            "r.provider, r.model, r.endpoint, r.endpoint_model "
            "FROM batch_runs b LEFT JOIN results r ON r.result_id = b.result_id WHERE b.batch_id=? ORDER BY b.n", (batch_id,))
        for r in rows:
            r["tools"] = _load(r["tools"]) or []
            for c in ("flags", "usage", "params", "review"):
                r[c] = _load(r[c])
        return rows

    JUDGED = "t.spec LIKE '%\"judge\": \"%'"  # the batch opted in to automatic review (spec["judge"] set)

    def results_to_judge(self, limit=16, skip=()):
        """Results of judged batches that still have a check waiting for a reviewer, oldest first, less `skip`."""
        skip = sorted(skip)
        extra = f" AND r.result_id NOT IN ({', '.join('?' * len(skip))})" if skip else ""
        return [r["result_id"] for r in self._all(
            "SELECT r.result_id FROM results r JOIN batch_runs b ON b.result_id = r.result_id "
            f"JOIN batches t ON t.batch_id = b.batch_id WHERE {self.JUDGED} AND r.check_outcomes LIKE '%\"needs_judge\"%'"
            f"{extra} ORDER BY r.result_id LIMIT ?", (*skip, limit))]

    def judge_counts(self, batch_id):
        """{"waiting": results with an undecided check, "judged": results a judge settled a check of}"""
        r = self._one("SELECT sum(r.check_outcomes LIKE '%\"needs_judge\"%') AS waiting, "
                      "sum(r.review LIKE '%\"auto\": true%') AS judged FROM results r JOIN batch_runs b "
                      "ON b.result_id = r.result_id WHERE b.batch_id = ?", (batch_id,))
        return {"waiting": r["waiting"] or 0, "judged": r["judged"] or 0}

    def add_reviews(self, result_id, reviews, verdict, check_outcomes, expect):
        """Append reviews and the verdict they give, unless the checks changed since they were read (a human review
        landed meanwhile). True when written."""
        with self.lock:
            cur = self._one("SELECT review, check_outcomes FROM results WHERE result_id=?", (result_id,))
            if cur is None or _load(cur["check_outcomes"]) != expect:
                return False
            prev = _load(cur["review"])
            history = prev if isinstance(prev, list) else ([prev] if prev else [])
            self.con.execute("UPDATE results SET review=?, verdict=?, check_outcomes=? WHERE result_id=?",
                             (_dump(history + list(reviews)), verdict, _dump(check_outcomes), result_id))
            self.con.commit()
            return True

    def count_batch_runs(self, batch_id, status=None):
        r = self._one("SELECT count(*) AS n FROM batch_runs WHERE batch_id=?" + (" AND status=?" if status else ""),
                      (batch_id, status) if status else (batch_id,))
        return r["n"]

    def update_batch(self, batch_id, **fields):
        cols = [c for c in fields if c in BATCH_COLUMNS and c != "batch_id"]
        self._write(f"UPDATE batches SET {', '.join(c + '=?' for c in cols)} WHERE batch_id=?",
                    [_dump(fields[c]) if c in ("spec", "plan") else fields[c] for c in cols] + [batch_id])

    def _set_batch_run(self, batch_id, n, fields):
        cols = [c for c in fields if c in BATCH_RUN_COLUMNS and c not in ("batch_id", "n")]
        self.con.execute(f"UPDATE batch_runs SET {', '.join(c + '=?' for c in cols)} WHERE batch_id=? AND n=?",
                         [_dump(fields[c]) if c == "tools" else fields[c] for c in cols] + [batch_id, n])

    def update_batch_run(self, batch_id, n, **fields):
        with self.lock:
            with self.con:
                self._set_batch_run(batch_id, n, fields)

    def move_batch_runs(self, batch_id, from_status, to_status):
        return self._write("UPDATE batch_runs SET status=? WHERE batch_id=? AND status=?",
                           (to_status, batch_id, from_status)).rowcount

    def recover_batches(self):
        """At startup: a batch that was running is paused, and its runs that were in flight go back to pending (their
        model calls died with the server, nothing was stored). Returns the number of batches paused."""
        with self.lock:
            with self.con:
                ids = [r[0] for r in self.con.execute("SELECT batch_id FROM batches WHERE status='running'")]
                for bid in ids:
                    self.con.execute("UPDATE batches SET status='paused', note=? WHERE batch_id=?", (RESTARTED, bid))
                self.con.execute("UPDATE batch_runs SET status='pending', started_at=NULL WHERE status='running' AND batch_id IN "
                                 "(SELECT batch_id FROM batches WHERE status IN ('queued', 'paused'))")
                # a cancelled batch's runs that were in flight are not coming back
                self.con.execute("UPDATE batch_runs SET status='cancelled' WHERE status='running'")
            return len(ids)

    def backup_to(self, path):
        with self.lock:
            target = sqlite3.connect(path)
            try:
                self.con.backup(target)
            finally:
                target.close()
