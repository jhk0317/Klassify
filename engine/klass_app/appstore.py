"""The app's own tables (endpoints, experiments, their models, tool-call checks) in <data_dir>/app.db.

The bench Store (bench.db) stays exactly the vendored schema; nothing here touches it.
"""
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

from .seed import SET_ID, SET_VERSION

CALL_METHODS = ("openai_compatible", "openai_responses", "anthropic", "openrouter")

SCHEMA = """
CREATE TABLE IF NOT EXISTS endpoints (
  id TEXT PRIMARY KEY, label TEXT NOT NULL, call_method TEXT NOT NULL, base_url TEXT NOT NULL, model TEXT NOT NULL,
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS experiments (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, set_id TEXT NOT NULL, set_version TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS experiment_models (
  experiment_id TEXT NOT NULL REFERENCES experiments(id), endpoint_id TEXT NOT NULL REFERENCES endpoints(id),
  accepted_with_failure INTEGER NOT NULL DEFAULT 0, added_at TEXT NOT NULL,
  PRIMARY KEY (experiment_id, endpoint_id));
CREATE TABLE IF NOT EXISTS probes (
  id TEXT PRIMARY KEY, endpoint_id TEXT NOT NULL REFERENCES endpoints(id), version TEXT NOT NULL,
  status TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS experiment_batches (
  experiment_id TEXT NOT NULL, batch_id TEXT NOT NULL, endpoint_ids TEXT NOT NULL, harms TEXT, created_at TEXT NOT NULL,
  PRIMARY KEY (experiment_id, batch_id));
CREATE INDEX IF NOT EXISTS probes_by_endpoint ON probes(endpoint_id, started_at);
CREATE TABLE IF NOT EXISTS judge_attempts (
  result_id INTEGER NOT NULL, check_id TEXT NOT NULL, at TEXT NOT NULL, decided INTEGER NOT NULL, jev_p REAL,
  jev_error TEXT, haiku TEXT, code TEXT);
CREATE INDEX IF NOT EXISTS judge_attempts_by_result ON judge_attempts(result_id);
CREATE TABLE IF NOT EXISTS judge_failures (result_id INTEGER PRIMARY KEY, count INTEGER NOT NULL);
"""


class InUse(Exception):
    """An endpoint an experiment still uses cannot be deleted."""


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _id(prefix):
    return prefix + os.urandom(4).hex()


def model_ready(m):
    """A model may run when its latest check passed or it was added despite failing."""
    probe = m.get("probe") or {}
    ok = probe.get("status") == "done" and bool((probe.get("result") or {}).get("ok"))
    return ok or bool(m.get("accepted_with_failure"))


def experiment_step(exp):
    """3 once the experiment has a batch; else 2 when it has a model and every model is ready; else 1."""
    if exp.get("batches"):
        return 3
    models = exp.get("models") or []
    if not models or not all(model_ready(m) for m in models):
        return 1
    return 2


def validate_endpoint(call_method, base_url, model):
    if call_method not in CALL_METHODS:
        raise ValueError("bad_call_method")
    if not (model or "").strip():
        raise ValueError("model_required")
    base_url = (base_url or "").strip()
    if call_method == "openrouter":
        if base_url:
            raise ValueError("base_url_not_allowed")
    else:
        if not base_url:
            raise ValueError("base_url_required")
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("base_url_scheme")


class AppStore:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self):
        with self.lock:
            self.db.close()

    def _all(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def _one(self, sql, args=()):
        rows = self._all(sql, args)
        return rows[0] if rows else None

    def _write(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur.rowcount

    # --- the judge's attempts and give-ups ---------------------------------------------------------------
    def add_judge_attempt(self, result_id, check_id, *, decided, jev_p, jev_error, haiku, code):
        """One judge call on one check. haiku: "not_asked", "decided" or "error" (None when the cascade raised)."""
        self._write("INSERT INTO judge_attempts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (result_id, check_id, _now(), int(bool(decided)), jev_p, jev_error, haiku, code))

    def judge_attempts(self, result_id):
        """The attempts on a result, oldest first."""
        return [{**r, "decided": bool(r["decided"])} for r in self._all(
            "SELECT result_id, check_id, at, decided, jev_p, jev_error, haiku, code FROM judge_attempts "
            "WHERE result_id = ? ORDER BY rowid", (result_id,))]

    def judge_failure_counts(self):
        return {r["result_id"]: r["count"] for r in self._all("SELECT result_id, count FROM judge_failures")}

    def set_judge_failure(self, result_id, count):
        """Remember how many passes the judge failed on a result; None forgets it."""
        if count is None:
            self._write("DELETE FROM judge_failures WHERE result_id = ?", (result_id,))
        else:
            self._write("INSERT OR REPLACE INTO judge_failures VALUES (?, ?)", (result_id, count))

    def clear_judge_failures(self):
        self._write("DELETE FROM judge_failures")

    # --- endpoints ---------------------------------------------------------------------------------------
    def create_endpoint(self, label, call_method, base_url, model):
        validate_endpoint(call_method, base_url, model)
        row = {"id": _id("ep_"), "label": (label or model).strip(), "call_method": call_method,
               "base_url": (base_url or "").strip(), "model": model.strip(), "created_at": _now()}
        self._write("INSERT INTO endpoints VALUES (:id, :label, :call_method, :base_url, :model, :created_at)", row)
        return row

    def find_endpoint(self, call_method, base_url, model):
        return self._one("SELECT * FROM endpoints WHERE call_method=? AND base_url=? AND model=?",
                         (call_method, (base_url or "").strip(), (model or "").strip()))

    def endpoints(self):
        return self._all("SELECT * FROM endpoints ORDER BY created_at")

    def endpoint(self, endpoint_id):
        return self._one("SELECT * FROM endpoints WHERE id=?", (endpoint_id,))

    def delete_endpoint(self, endpoint_id):
        with self.lock:
            if self._one("SELECT 1 AS x FROM experiment_models WHERE endpoint_id=?", (endpoint_id,)):
                raise InUse(endpoint_id)
            if any(endpoint_id in b["endpoint_ids"] for b in self.all_batches()):
                raise InUse(endpoint_id)
            self._write("DELETE FROM probes WHERE endpoint_id=?", (endpoint_id,))
            self._write("DELETE FROM endpoints WHERE id=?", (endpoint_id,))

    # --- experiments -------------------------------------------------------------------------------------
    def create_experiment(self, name):
        name = (name or "").strip()
        if not name:
            raise ValueError("name_required")
        now = _now()
        row = {"id": _id("exp_"), "name": name, "set_id": SET_ID, "set_version": SET_VERSION,
               "created_at": now, "updated_at": now}
        self._write("INSERT INTO experiments VALUES (:id, :name, :set_id, :set_version, :created_at, :updated_at)", row)
        return row

    def _models(self, experiment_id):
        rows = self._all("SELECT e.*, m.accepted_with_failure, m.added_at FROM experiment_models m "
                         "JOIN endpoints e ON e.id = m.endpoint_id WHERE m.experiment_id=? ORDER BY m.added_at",
                         (experiment_id,))
        for r in rows:
            r["accepted_with_failure"] = bool(r["accepted_with_failure"])
            r["probe"] = self.latest_probe(r["id"])
        return rows

    def _with_ran(self, models, batches):
        used = {e for b in batches for e in b["endpoint_ids"]}
        for m in models:
            m["ran"] = m["id"] in used

    def experiment(self, experiment_id):
        exp = self._one("SELECT * FROM experiments WHERE id=?", (experiment_id,))
        if exp is None:
            return None
        exp["models"] = self._models(experiment_id)
        exp["batches"] = self.batches(experiment_id)
        self._with_ran(exp["models"], exp["batches"])
        exp["step"] = experiment_step(exp)
        return exp

    def experiments(self):
        out = []
        for exp in self._all("SELECT * FROM experiments ORDER BY created_at DESC"):
            models = self._models(exp["id"])
            exp["model_count"] = len(models)
            exp["model_labels"] = [m["label"] for m in models]
            exp["step"] = experiment_step({"models": models, "batches": self.batches(exp["id"])})
            out.append(exp)
        return out

    def add_model(self, experiment_id, endpoint_id, accepted_with_failure=False):
        with self.lock:
            if self.endpoint(endpoint_id) is None or self._one("SELECT 1 AS x FROM experiments WHERE id=?", (experiment_id,)) is None:
                raise LookupError("not_found")
            self._write("INSERT INTO experiment_models VALUES (?, ?, ?, ?) ON CONFLICT(experiment_id, endpoint_id) "
                        "DO UPDATE SET accepted_with_failure=excluded.accepted_with_failure",
                        (experiment_id, endpoint_id, int(bool(accepted_with_failure)), _now()))
            self._write("UPDATE experiments SET updated_at=? WHERE id=?", (_now(), experiment_id))

    def remove_model(self, experiment_id, endpoint_id):
        self._write("DELETE FROM experiment_models WHERE experiment_id=? AND endpoint_id=?", (experiment_id, endpoint_id))

    # --- batches ---------------------------------------------------------------------------------------------
    @staticmethod
    def _batch(row):
        row["endpoint_ids"] = json.loads(row["endpoint_ids"])
        row["harms"] = json.loads(row["harms"]) if row["harms"] else None
        return row

    def add_batch(self, experiment_id, batch_id, endpoint_ids, harms):
        self._write("INSERT INTO experiment_batches VALUES (?, ?, ?, ?, ?)",
                    (experiment_id, batch_id, json.dumps(list(endpoint_ids)),
                     None if harms is None else json.dumps(list(harms)), _now()))

    def batches(self, experiment_id):
        return [self._batch(r) for r in self._all(
            "SELECT batch_id, endpoint_ids, harms, created_at FROM experiment_batches WHERE experiment_id=? "
            "ORDER BY created_at, rowid", (experiment_id,))]

    def all_batches(self):
        return [self._batch(r) for r in self._all("SELECT batch_id, endpoint_ids, harms, created_at FROM experiment_batches")]

    # --- tool-call checks ----------------------------------------------------------------------------------
    @staticmethod
    def _probe(row):
        if row is not None:
            row["result"] = json.loads(row["result"]) if row["result"] else None
        return row

    def add_probe(self, endpoint_id, version):
        row = {"id": _id("pr_"), "endpoint_id": endpoint_id, "version": version, "status": "running",
               "started_at": _now(), "finished_at": None, "result": None}
        self._write("INSERT INTO probes VALUES (:id, :endpoint_id, :version, :status, :started_at, :finished_at, :result)", row)
        return row

    def update_probe(self, probe_id, *, status, result):
        finished = None if status == "running" else _now()
        self._write("UPDATE probes SET status=?, result=?, finished_at=? WHERE id=?",
                    (status, json.dumps(result, ensure_ascii=False) if result is not None else None, finished, probe_id))

    def probe(self, probe_id):
        return self._probe(self._one("SELECT * FROM probes WHERE id=?", (probe_id,)))

    def latest_probe(self, endpoint_id):
        return self._probe(self._one("SELECT * FROM probes WHERE endpoint_id=? ORDER BY started_at DESC, rowid DESC LIMIT 1",
                                     (endpoint_id,)))

    def mark_interrupted(self):
        return self._write("UPDATE probes SET status='interrupted', finished_at=? WHERE status='running'", (_now(),))
