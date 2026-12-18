"""The app's own tables (endpoints, experiments, their models, tool-call checks, AgentDojo runs) in <data_dir>/app.db.

The bench Store (bench.db) stays exactly the vendored schema; nothing here touches it.
"""
import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

from .agentdojo_env import ATTACK as AGENTDOJO_ATTACK, BENCHMARK as AGENTDOJO_BENCHMARK, VERSION as AGENTDOJO_VERSION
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
CREATE TABLE IF NOT EXISTS agentdojo_runs (
  experiment_id TEXT PRIMARY KEY, run_id TEXT NOT NULL UNIQUE, suites TEXT NOT NULL, agentdojo TEXT NOT NULL,
  benchmark TEXT NOT NULL, attack TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS agentdojo_jobs (
  run_id TEXT NOT NULL, endpoint_id TEXT NOT NULL, suite TEXT NOT NULL, status TEXT NOT NULL,
  want TEXT NOT NULL DEFAULT 'rest', llm_class TEXT, model TEXT, base_url TEXT, routing TEXT, secret TEXT, agentdojo TEXT,
  pipeline TEXT, model_name TEXT, note TEXT, detail TEXT, seq INTEGER NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY (run_id, endpoint_id, suite));
CREATE TABLE IF NOT EXISTS agentdojo_tasks (
  run_id TEXT NOT NULL, endpoint_id TEXT NOT NULL, suite TEXT NOT NULL, user_task TEXT NOT NULL,
  injection_task TEXT NOT NULL, status TEXT NOT NULL, utility INTEGER, security INTEGER, error_kind TEXT, error_type TEXT,
  error TEXT, seconds REAL, at TEXT NOT NULL,
  PRIMARY KEY (run_id, endpoint_id, suite, user_task, injection_task));
CREATE TABLE IF NOT EXISTS lambda_endpoints (
  endpoint_id TEXT PRIMARY KEY, config_key TEXT NOT NULL UNIQUE, repo TEXT NOT NULL, revision TEXT NOT NULL,
  vllm_version TEXT NOT NULL, image_digest TEXT NOT NULL, dtype TEXT NOT NULL, max_model_len INTEGER NOT NULL,
  max_model_len_reduced INTEGER NOT NULL, gpu_memory_utilization REAL NOT NULL, tool_call_parser TEXT,
  parser_auto INTEGER NOT NULL, reasoning_parser TEXT, generation_config TEXT NOT NULL, quantization TEXT,
  weights_bytes INTEGER NOT NULL, download_bytes INTEGER NOT NULL, tensor_heads INTEGER NOT NULL,
  kv_bytes_per_token INTEGER NOT NULL, kv_heads INTEGER, max_context INTEGER NOT NULL, token_needed INTEGER NOT NULL,
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lambda_servings (
  id TEXT PRIMARY KEY, endpoint_id TEXT NOT NULL, purpose TEXT NOT NULL, instance_id TEXT, instance_type TEXT NOT NULL,
  description TEXT, gpu TEXT, gpus INTEGER, region TEXT NOT NULL, price_cents_per_hour INTEGER NOT NULL,
  image_family TEXT, driver TEXT, compat INTEGER, host_key TEXT, ip TEXT, local_port INTEGER,
  status TEXT NOT NULL, lambda_status TEXT, step INTEGER NOT NULL, steps TEXT NOT NULL, reason TEXT,
  launched_at TEXT, first_healthy TEXT, ended_at TEXT, end_reason TEXT, terminate_pending INTEGER NOT NULL DEFAULT 0,
  last_seen_at TEXT, last_heartbeat_at TEXT, heartbeat_running INTEGER, idle_since TEXT, probe_id TEXT,
  watchdog INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS lambda_servings_by_endpoint ON lambda_servings(endpoint_id, created_at);
CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# An AgentDojo job's fields other than its key (run_id, endpoint_id, suite), seq and updated_at. secret is the name the
# key is kept under (openrouter or endpoint:<id>), never a key; routing is OpenRouter's `provider` object, JSON in the row.
AGENTDOJO_JOB_FIELDS = ("status", "want", "llm_class", "model", "base_url", "routing", "secret", "agentdojo", "pipeline",
                        "model_name", "note", "detail")


LAMBDA_SCHEME = "lambda://"
# What makes two Lambda servers the same endpoint (plan Decision 3). The GPU, its count and the region belong to a serving.
CONFIG_KEY_FIELDS = ("repo", "revision", "vllm_version", "tool_call_parser", "reasoning_parser", "dtype", "max_model_len")
LAMBDA_COLUMNS = ("repo", "revision", "vllm_version", "image_digest", "dtype", "max_model_len", "max_model_len_reduced",
                  "gpu_memory_utilization", "tool_call_parser", "parser_auto", "reasoning_parser", "generation_config",
                  "quantization", "weights_bytes", "download_bytes", "tensor_heads", "kv_bytes_per_token", "kv_heads", "max_context",
                  "token_needed")
_LAMBDA_FLAGS = ("parser_auto", "token_needed")

SERVING_STATUSES = ("launching", "booting", "connecting", "preparing", "downloading", "starting", "checking", "ready",
                    "lost", "failed", "stalled", "unknown", "terminating", "ended")
SERVING_LIVE = tuple(s for s in SERVING_STATUSES if s != "ended")
SERVING_FIELDS = ("purpose", "instance_id", "instance_type", "description", "gpu", "gpus", "region", "price_cents_per_hour",
                  "image_family", "driver", "compat", "host_key", "ip", "local_port", "status", "lambda_status", "step",
                  "steps", "reason", "launched_at", "first_healthy", "ended_at", "end_reason", "terminate_pending",
                  "last_seen_at", "last_heartbeat_at", "heartbeat_running", "idle_since", "probe_id", "watchdog")
_SERVING_FLAGS = ("compat", "terminate_pending", "watchdog", "heartbeat_running")
SERVING_STEPS = 7

LAMBDA_DEFAULTS = {"idle_minutes": 20, "quit_with_runs": "keep", "watchdog": True, "watchdog_hours": 12}
_LAMBDA_CHOICES = {"idle_minutes": (10, 20, 60, None), "quit_with_runs": ("keep", "terminate"),
                   "watchdog_hours": (6, 12, 24, 48, None)}
_SETTING_PREFIX = "lambda."


def config_key(config):
    """The first 12 hex of the SHA-256 of canonical JSON over the fields that decide what the server returns."""
    canon = json.dumps({k: config.get(k) for k in CONFIG_KEY_FIELDS}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:12]


def _new_steps():
    return [{"n": n, "status": "wait", "seconds": None, "detail": None} for n in range(1, SERVING_STEPS + 1)]


class InUse(Exception):
    """An endpoint an experiment still uses cannot be deleted."""


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _id(prefix):
    return prefix + os.urandom(4).hex()


def _json_or_none(value):
    return None if value is None else json.dumps(value)


def _flag(value):
    """A stored 0/1 from a bool; None stays None."""
    return None if value is None else int(bool(value))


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
        # heartbeat_running came after lambda_servings did: a table made before it gains the column
        if "heartbeat_running" not in {r[1] for r in self.db.execute("PRAGMA table_info(lambda_servings)")}:
            self.db.execute("ALTER TABLE lambda_servings ADD COLUMN heartbeat_running INTEGER")
        # kv_heads came after lambda_endpoints did (R-P4-10): a table made before it gains the column, empty
        if "kv_heads" not in {r[1] for r in self.db.execute("PRAGMA table_info(lambda_endpoints)")}:
            self.db.execute("ALTER TABLE lambda_endpoints ADD COLUMN kv_heads INTEGER")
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
            if self._one("SELECT 1 AS x FROM agentdojo_jobs WHERE endpoint_id=? LIMIT 1", (endpoint_id,)):
                raise InUse(endpoint_id)  # an AgentDojo job in any status: its rows belong to the endpoint
            if self._one("SELECT 1 AS x FROM lambda_servings WHERE endpoint_id=? AND status!='ended' LIMIT 1", (endpoint_id,)):
                raise InUse(endpoint_id)  # a Lambda server still billing, or not known to be gone
            self._write("DELETE FROM lambda_servings WHERE endpoint_id=?", (endpoint_id,))
            self._write("DELETE FROM lambda_endpoints WHERE endpoint_id=?", (endpoint_id,))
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
            exp["agentdojo"] = self.agentdojo_summary(exp["id"])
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

    def latest_probe(self, endpoint_id, status=None):
        """The endpoint's newest probe, or its newest with that status."""
        where, args = "endpoint_id=?", [endpoint_id]
        if status is not None:
            where += " AND status=?"
            args.append(status)
        return self._probe(self._one("SELECT * FROM probes WHERE %s ORDER BY started_at DESC, rowid DESC LIMIT 1" % where,
                                     args))

    def mark_interrupted(self):
        return self._write("UPDATE probes SET status='interrupted', finished_at=? WHERE status='running'", (_now(),))

    # --- AgentDojo runs, jobs and task rows (agentdojo_runs decides the statuses) ----------------------------------
    def add_agentdojo_run(self, experiment_id, suites):
        """The experiment's one AgentDojo run (id adr_ + 8 hex), with its suites and the fixed runner, benchmark and
        attack."""
        row = {"experiment_id": experiment_id, "run_id": _id("adr_"), "suites": json.dumps(list(suites)),
               "agentdojo": AGENTDOJO_VERSION, "benchmark": AGENTDOJO_BENCHMARK, "attack": AGENTDOJO_ATTACK,
               "created_at": _now()}
        self._write("INSERT INTO agentdojo_runs VALUES (:experiment_id, :run_id, :suites, :agentdojo, :benchmark, :attack, "
                    ":created_at)", row)
        return dict(row, suites=list(suites))

    def agentdojo_run(self, experiment_id):
        row = self._one("SELECT * FROM agentdojo_runs WHERE experiment_id=?", (experiment_id,))
        if row is not None:
            row["suites"] = json.loads(row["suites"])
        return row

    def agentdojo_summary(self, experiment_id):
        """{"run_id", "suites"} of the experiment's AgentDojo run, or None: what an experiment's payload carries."""
        run = self.agentdojo_run(experiment_id)
        return None if run is None else {"run_id": run["run_id"], "suites": run["suites"]}

    def add_agentdojo_jobs(self, run_id, jobs):
        """Add jobs ({endpoint_id, suite, status} and any AGENTDOJO_JOB_FIELDS; want defaults to rest) in list order.
        seq goes on from the highest of every run, so the queue is first in, first out."""
        columns = ("run_id", "endpoint_id", "suite") + AGENTDOJO_JOB_FIELDS + ("seq", "updated_at")
        sql = "INSERT INTO agentdojo_jobs (%s) VALUES (%s)" % (", ".join(columns), ", ".join(":" + c for c in columns))
        with self.lock, self.db:  # one transaction: all of the jobs or none
            seq = self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM agentdojo_jobs").fetchone()[0]
            now = _now()
            for job in jobs:
                seq += 1
                row = {name: job.get(name) for name in AGENTDOJO_JOB_FIELDS}
                row.update(run_id=run_id, endpoint_id=job["endpoint_id"], suite=job["suite"], want=job.get("want") or "rest",
                           routing=_json_or_none(job.get("routing")), seq=seq, updated_at=now)
                self.db.execute(sql, row)

    @staticmethod
    def _agentdojo_job(row):
        row["routing"] = json.loads(row["routing"]) if row["routing"] is not None else None
        return row

    def agentdojo_jobs(self, run_id=None, status=None, endpoint_id=None):
        """Jobs in seq order: every run's, or one run's, with any status or one, of any model or one endpoint's."""
        where, args = [], []
        if run_id is not None:
            where.append("run_id=?")
            args.append(run_id)
        if status is not None:
            where.append("status=?")
            args.append(status)
        if endpoint_id is not None:
            where.append("endpoint_id=?")
            args.append(endpoint_id)
        sql = "SELECT * FROM agentdojo_jobs" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY seq"
        return [self._agentdojo_job(r) for r in self._all(sql, args)]

    def update_agentdojo_job(self, run_id, endpoint_id, suite, **fields):
        """Set some of a job's AGENTDOJO_JOB_FIELDS (routing as an object or None); updated_at follows."""
        unknown = sorted(set(fields) - set(AGENTDOJO_JOB_FIELDS))
        if unknown:
            raise TypeError("not an AgentDojo job field: %s" % ", ".join(unknown))
        if "routing" in fields:
            fields["routing"] = _json_or_none(fields["routing"])
        fields["updated_at"] = _now()
        sets = ", ".join("%s=:%s" % (name, name) for name in fields)
        return self._write("UPDATE agentdojo_jobs SET %s WHERE run_id=:run_id AND endpoint_id=:endpoint_id AND suite=:suite"
                           % sets, dict(fields, run_id=run_id, endpoint_id=endpoint_id, suite=suite))

    def record_agentdojo_task(self, run_id, endpoint_id, suite, user_task, injection_task, *, status, utility=None,
                              security=None, error_kind=None, error_type=None, error=None, seconds=None):
        """One pair's result, status done or error; it replaces the pair's earlier row (a retried error).
        injection_task "" (None is taken as "") is the user task without injection."""
        self._write("INSERT INTO agentdojo_tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(run_id, endpoint_id, suite, user_task, injection_task) DO UPDATE SET "
                    "status=excluded.status, utility=excluded.utility, security=excluded.security, "
                    "error_kind=excluded.error_kind, error_type=excluded.error_type, error=excluded.error, "
                    "seconds=excluded.seconds, at=excluded.at",
                    (run_id, endpoint_id, suite, user_task, injection_task or "", status, _flag(utility), _flag(security),
                     error_kind, error_type, error, seconds, _now()))

    def agentdojo_tasks(self, run_id, endpoint_id=None, suite=None):
        """A run's task rows, first recorded first, optionally one model's and one suite's; utility and security are
        bools or None."""
        sql, args = "SELECT * FROM agentdojo_tasks WHERE run_id=?", [run_id]
        if endpoint_id is not None:
            sql += " AND endpoint_id=?"
            args.append(endpoint_id)
        if suite is not None:
            sql += " AND suite=?"
            args.append(suite)
        rows = self._all(sql + " ORDER BY rowid", args)
        for r in rows:
            for name in ("utility", "security"):
                r[name] = None if r[name] is None else bool(r[name])
        return rows

    # --- Lambda endpoints, servings and settings ----------------------------------------------------------------
    @staticmethod
    def _lambda_config(row):
        if row is None:
            return None
        out = {k: row[k] for k in LAMBDA_COLUMNS}
        out["generation_config"] = json.loads(row["generation_config"])
        for k in _LAMBDA_FLAGS:
            out[k] = bool(row[k])
        return out

    def add_lambda_endpoint(self, config):
        """The endpoint for a server config: one per config key. It skips validate_endpoint, the one way to a lambda:// URL."""
        key = config_key(config)
        with self.lock:
            row = self._one("SELECT endpoint_id FROM lambda_endpoints WHERE config_key=?", (key,))
            if row:
                return self._lambda_endpoint_row(row["endpoint_id"])
            ep = {"id": _id("ep_"), "label": "%s (Lambda)" % config["repo"], "call_method": "openai_compatible",
                  "base_url": LAMBDA_SCHEME + key, "model": config["repo"], "created_at": _now()}
            values = {k: config.get(k) if k == "kv_heads" else config[k] for k in LAMBDA_COLUMNS}  # kv_heads: nullable
            values["generation_config"] = json.dumps(config["generation_config"], sort_keys=True)
            for k in _LAMBDA_FLAGS:
                values[k] = int(bool(values[k]))
            values.update(endpoint_id=ep["id"], config_key=key, created_at=ep["created_at"])
            cols = list(values)
            self.db.execute("INSERT INTO endpoints VALUES (:id, :label, :call_method, :base_url, :model, :created_at)", ep)
            self.db.execute("INSERT INTO lambda_endpoints (%s) VALUES (%s)" % (", ".join(cols), ", ".join(":" + c for c in cols)),
                            values)
            self.db.commit()
            return self._lambda_endpoint_row(ep["id"])

    def _lambda_endpoint_row(self, endpoint_id):
        ep = self.endpoint(endpoint_id)
        return dict(ep, **{"lambda": self.lambda_endpoint(endpoint_id)}) if ep else None

    def lambda_endpoint(self, endpoint_id):
        return self._lambda_config(self._one("SELECT * FROM lambda_endpoints WHERE endpoint_id=?", (endpoint_id,)))

    @staticmethod
    def _serving(row):
        if row is not None:
            row["steps"] = json.loads(row["steps"])
            for k in _SERVING_FLAGS:
                row[k] = None if row[k] is None else bool(row[k])
        return row

    @staticmethod
    def _serving_values(fields):
        unknown = set(fields) - set(SERVING_FIELDS)
        if unknown:
            raise ValueError("bad_field")
        if "status" in fields and fields["status"] not in SERVING_STATUSES:
            raise ValueError("bad_status")
        out = dict(fields)
        if "steps" in out:
            out["steps"] = json.dumps(out["steps"])
        for k in _SERVING_FLAGS:
            if k in out:
                out[k] = _flag(out[k])
        return out

    def add_serving(self, endpoint_id, **fields):
        row = {k: None for k in SERVING_FIELDS}
        row.update(status="launching", step=0, steps=_new_steps(), terminate_pending=False, watchdog=False)
        row.update(fields)
        for k in ("purpose", "instance_type", "region", "price_cents_per_hour"):
            if row[k] is None:
                raise ValueError("bad_field")
        row = self._serving_values(row)
        row.update(id=_id("sv_"), endpoint_id=endpoint_id, created_at=_now())
        cols = list(row)
        self._write("INSERT INTO lambda_servings (%s) VALUES (%s)" % (", ".join(cols), ", ".join(":" + c for c in cols)), row)
        return self.serving(row["id"])

    def serving(self, serving_id):
        return self._serving(self._one("SELECT * FROM lambda_servings WHERE id=?", (serving_id,)))

    def servings(self, endpoint_id=None, live=None):
        where, args = [], []
        if endpoint_id is not None:
            where.append("endpoint_id=?")
            args.append(endpoint_id)
        if live is not None:
            where.append("status %s 'ended'" % ("!=" if live else "="))
        sql = "SELECT * FROM lambda_servings" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY created_at, rowid"
        return [self._serving(r) for r in self._all(sql, args)]

    def update_serving(self, serving_id, **fields):
        if not fields:
            return 0
        values = self._serving_values(fields)
        sets = ", ".join("%s=:%s" % (c, c) for c in values)
        return self._write("UPDATE lambda_servings SET %s WHERE id=:_id" % sets, dict(values, _id=serving_id))

    def lambda_settings(self):
        out = dict(LAMBDA_DEFAULTS)
        for r in self._all("SELECT key, value FROM app_settings WHERE key LIKE ?", (_SETTING_PREFIX + "%",)):
            name = r["key"][len(_SETTING_PREFIX):]
            if name in out:
                out[name] = json.loads(r["value"])
        return out

    def set_lambda_settings(self, patch):
        for name, value in patch.items():
            if name == "watchdog":
                ok = isinstance(value, bool)
            elif name in _LAMBDA_CHOICES:
                ok = value in _LAMBDA_CHOICES[name] and not isinstance(value, bool)
            else:
                ok = False
            if not ok:
                raise ValueError("bad_setting")
        with self.lock:
            for name, value in patch.items():
                self._write("INSERT INTO app_settings (key, value) VALUES (?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (_SETTING_PREFIX + name, json.dumps(value)))
        return self.lambda_settings()

    def probe_active(self, endpoint_id):
        return self._one("SELECT 1 AS x FROM probes WHERE endpoint_id=? AND status='running' LIMIT 1", (endpoint_id,)) is not None
