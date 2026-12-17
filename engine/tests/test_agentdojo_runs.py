"""klass_app.agentdojo_runs: an experiment's AgentDojo run, its jobs per model and suite, the task rows, and the actions
(start, pause, resume, retry errors) that decide which pairs the next runner process gets.

The store is a real AppStore. The environment reads a real marker (klassify.json with the v1.2.2 ids) while the test
sets its state and counts install() calls. The scheduler is a recording stub. No child process runs."""
import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from klass_app import agentdojo_env as ae
from klass_app.agentdojo_llm import openrouter_routing, spec_for
from klass_app.agentdojo_runs import Refused, finish_job, pairs_for, pause, resume, retry_errors, run_status, start
from klass_app.appstore import AppStore
from klass_app.secrets import Secrets
from tests import fake_agentdojo_python as fake

GUARD = "/nonexistent/klassify-tests-python"
KEY = "fake-agentdojo-key-0001"
ALL = list(ae.SUITES)
OPENROUTER_MODEL = "anthropic/claude-haiku-4.5"


class Env(ae.AgentDojoEnv):
    """The environment's own marker reading (suites()) over a marker holding the v1.2.2 ids; the state is the test's
    and install() calls are counted."""

    def __init__(self, data_dir, state="ready"):
        ae.AgentDojoEnv.__init__(self, data_dir, base=GUARD)
        self.state, self.installs, self.install_raises = state, 0, None
        os.makedirs(self.env_dir)
        with open(os.path.join(self.env_dir, ae.MARKER), "w", encoding="utf-8") as f:
            json.dump({"suites": fake.CHECK["suites"]}, f)

    def status(self):
        return {"state": self.state}

    def install(self, again=False):
        self.installs += 1
        if self.install_raises is not None:
            raise self.install_raises
        return self.status()


class Scheduler:
    """ctx.agentdojo, recording wake() and halt(run_id)."""

    def __init__(self):
        self.calls = []

    def wake(self):
        self.calls.append("wake")

    def halt(self, run_id):
        self.calls.append(("halt", run_id))


class Ctx:
    def __init__(self, data_dir, state="ready"):
        self.app = AppStore(os.path.join(data_dir, "app.db"))
        self.secrets = Secrets()
        self.agentdojo_env = Env(data_dir, state)
        self.agentdojo = Scheduler()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="klass-agentdojo-runs-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ctx = Ctx(self.tmp)
        self.addCleanup(self.ctx.app.close)
        self.app = self.ctx.app
        self.exp_id = self.app.create_experiment("AgentDojo")["id"]

    def model(self, call_method="openai_compatible", model="m-a", base_url="http://127.0.0.1:8000/v1", exp_id=None):
        ep = self.app.create_endpoint(model, call_method, base_url, model)
        self.app.add_model(exp_id or self.exp_id, ep["id"])
        return ep["id"]

    def responses_model(self, model="gpt-x", exp_id=None):
        return self.model("openai_responses", model, "https://api.openai.com/v1", exp_id)

    def openrouter_model(self, exp_id=None):
        return self.model("openrouter", OPENROUTER_MODEL, "", exp_id)

    def start(self, suites=None, exp_id=None):
        return start(self.ctx, self.app.experiment(exp_id or self.exp_id), list(ALL if suites is None else suites))

    def jobs(self, run_id):
        return self.app.agentdojo_jobs(run_id)

    def job(self, run_id, endpoint_id, suite):
        return next(j for j in self.jobs(run_id) if (j["endpoint_id"], j["suite"]) == (endpoint_id, suite))

    def refused(self, fn, *args):
        with self.assertRaises(Refused) as cm:
            fn(*args)
        return cm.exception.status, cm.exception.code

    def done(self, run_id, endpoint_id, suite, user, inj=""):
        self.app.record_agentdojo_task(run_id, endpoint_id, suite, user, inj, status="done", utility=True,
                                       security=False, seconds=1.5)

    def error(self, run_id, endpoint_id, suite, user, inj=""):
        self.app.record_agentdojo_task(run_id, endpoint_id, suite, user, inj, status="error", error_kind="other",
                                       error_type="APIError", error="boom", seconds=0.5)


class StartTest(Base):
    def test_start_makes_one_job_per_model_and_suite(self):
        self.ctx.agentdojo_env.state = "none"
        a = self.model(model="m-a")
        b = self.model("anthropic", "claude-x", "https://api.anthropic.com/v1")
        got = self.start(["workspace", "travel", "banking"])
        self.assertRegex(got["run_id"], r"^adr_[0-9a-f]{8}$")
        self.assertEqual((got["started"], got["excluded"]), ([a, b], []))

        jobs = self.jobs(got["run_id"])
        self.assertEqual([(j["endpoint_id"], j["suite"]) for j in jobs], [
            (a, "workspace"), (a, "travel"), (a, "banking"), (b, "workspace"), (b, "travel"), (b, "banking")])
        seqs = [j["seq"] for j in jobs]
        self.assertEqual(seqs, sorted(set(seqs)))
        self.assertEqual({(j["status"], j["want"], j["note"]) for j in jobs}, {("queued", "rest", None)})
        self.assertEqual(self.ctx.agentdojo_env.installs, 1)
        self.assertEqual(self.ctx.agentdojo.calls, ["wake"])

        def spec(j):
            return j["llm_class"], j["model"], j["base_url"], j["routing"], j["secret"]

        self.assertEqual(spec(jobs[0]), ("OpenAILLM", "m-a", "http://127.0.0.1:8000/v1", None, "endpoint:" + a))
        self.assertEqual(spec(jobs[3]), ("AnthropicLLM", "claude-x", "https://api.anthropic.com", None, "endpoint:" + b))

        run = self.app.agentdojo_run(self.exp_id)
        self.assertEqual({k: run[k] for k in ("experiment_id", "run_id", "suites", "agentdojo", "benchmark", "attack")},
                         {"experiment_id": self.exp_id, "run_id": got["run_id"], "suites": ["workspace", "travel", "banking"],
                          "agentdojo": "0.1.35", "benchmark": "v1.2.2", "attack": "important_instructions"})

    def test_install_only_when_the_env_needs_one(self):
        for state, installs in (("none", 1), ("stale", 1), ("failed", 1), ("ready", 0), ("installing", 0)):
            with self.subTest(state=state):
                self.ctx.agentdojo_env.state, self.ctx.agentdojo_env.installs = state, 0
                exp_id = self.app.create_experiment(state)["id"]
                self.model(model="m-" + state, exp_id=exp_id)
                self.start(["banking"], exp_id)
                self.assertEqual(self.ctx.agentdojo_env.installs, installs)
                self.assertEqual(self.ctx.agentdojo.calls[-1], "wake")

    def test_install_found_unavailable_leaves_jobs_waiting(self):
        # status() said none before the version probe answered; install() then finds the Python too old
        env = self.ctx.agentdojo_env
        env.state, env.install_raises = "none", ae.EnvUnavailable("python", "Python 3.9.6")
        a = self.model()
        got = self.start(["banking"])
        self.assertEqual((got["started"], env.installs, self.ctx.agentdojo.calls), ([a], 1, ["wake"]))
        env.state = "unavailable"
        self.assertEqual(self.jobs(got["run_id"])[0]["status"], "queued")
        self.assertEqual(run_status(self.ctx, self.app.agentdojo_run(self.exp_id)), "waiting_env")

    def test_openrouter_job_records_routing_and_secret_name(self):
        self.ctx.secrets.set("openrouter", KEY)
        o = self.openrouter_model()
        run_id = self.start(["slack"])["run_id"]
        job = self.jobs(run_id)[0]
        want = spec_for(self.app.endpoint(o))
        self.assertEqual((job["llm_class"], job["model"], job["base_url"], job["secret"]),
                         ("OpenAILLM", OPENROUTER_MODEL, want["base_url"], "openrouter"))
        self.assertEqual(job["routing"], openrouter_routing(OPENROUTER_MODEL)[1])
        self.assertEqual(job["routing"], want["extra_body"]["provider"])

    def test_responses_model_is_excluded_with_reason(self):
        a = self.model()
        r = self.responses_model()
        got = self.start(["banking", "slack"])
        self.assertEqual((got["started"], got["excluded"]), ([a], [r]))
        excluded = [j for j in self.jobs(got["run_id"]) if j["endpoint_id"] == r]
        self.assertEqual([(j["suite"], j["status"], j["note"], j["llm_class"], j["secret"]) for j in excluded],
                         [("banking", "excluded", "call_method", None, None), ("slack", "excluded", "call_method", None, None)])

        self.responses_model("gpt-y")  # a later model with no AgentDojo class: nothing new can run
        self.assertEqual(self.refused(self.start, ["banking", "slack"]), (400, "no_model"))
        self.assertEqual(len(self.jobs(got["run_id"])), 4)

    def test_openrouter_id_without_a_slash_is_excluded_with_reason(self):
        a = self.model()
        bad = self.model("openrouter", "gpt-4o", "")  # spec_for raises ValueError: no vendor/ prefix
        got = self.start(["banking", "slack"])
        self.assertEqual((got["started"], got["excluded"]), ([a], [bad]))
        self.assertEqual([(j["endpoint_id"], j["suite"], j["status"], j["note"], j["llm_class"], j["secret"])
                          for j in self.jobs(got["run_id"])], [
            (a, "banking", "queued", None, "OpenAILLM", "endpoint:" + a),
            (a, "slack", "queued", None, "OpenAILLM", "endpoint:" + a),
            (bad, "banking", "excluded", "model_id", None, None),
            (bad, "slack", "excluded", "model_id", None, None)])
        self.assertEqual(self.ctx.agentdojo.calls, ["wake"])

    def test_second_start_runs_only_new_models(self):
        a = self.model(model="m-a")
        first = self.start(["banking"])
        self.app.update_agentdojo_job(first["run_id"], a, "banking", status="done")
        b = self.model(model="m-b")
        second = self.start(["banking"])
        self.assertEqual(second["run_id"], first["run_id"])
        self.assertEqual((second["started"], second["excluded"]), ([b], []))
        jobs = self.jobs(first["run_id"])
        self.assertEqual([(j["endpoint_id"], j["status"]) for j in jobs], [(a, "done"), (b, "queued")])
        self.assertLess(jobs[0]["seq"], jobs[1]["seq"])
        self.assertEqual(self.ctx.agentdojo.calls, ["wake", "wake"])
        self.assertEqual(self.refused(self.start, ["banking"]), (400, "nothing_to_run"))

    def test_seq_is_first_in_first_out_across_runs(self):
        a = self.model(model="m-a")
        other = self.app.create_experiment("other")["id"]
        c = self.model(model="m-c", exp_id=other)
        first = self.start(["banking"])["run_id"]
        second = self.start(["banking"], other)["run_id"]
        b = self.model(model="m-b")
        self.start(["banking"])
        self.assertEqual([(j["run_id"], j["endpoint_id"]) for j in self.app.agentdojo_jobs()],
                         [(first, a), (second, c), (first, b)])
        self.assertEqual([j["endpoint_id"] for j in self.app.agentdojo_jobs(status="queued")], [a, c, b])

    def test_selection_locked(self):
        self.model(model="m-a")
        run_id = self.start(["workspace", "banking"])["run_id"]
        self.model(model="m-b")
        for suites in (["workspace"], ["workspace", "banking", "slack"], ALL):
            with self.subTest(suites=suites):
                self.assertEqual(self.refused(self.start, suites), (409, "selection_locked"))
        self.assertEqual(len(self.jobs(run_id)), 2)
        got = self.start(["banking", "workspace"])  # the same selection, another order
        self.assertEqual(got["run_id"], run_id)
        self.assertEqual(self.app.agentdojo_run(self.exp_id)["suites"], ["workspace", "banking"])
        self.assertEqual(len(self.jobs(run_id)), 4)

    def test_refused_start_writes_nothing(self):
        self.model()
        for suites in ([], ["banking", "banking"], ["chess"], "banking", None, [1]):
            with self.subTest(suites=suites):
                with self.assertRaises(Refused) as cm:
                    start(self.ctx, self.app.experiment(self.exp_id), suites)
                self.assertEqual((cm.exception.status, cm.exception.code), (400, "bad_suites"))

        empty = self.app.create_experiment("no models")["id"]
        self.assertEqual(self.refused(self.start, ALL, empty), (400, "nothing_to_run"))

        only_excluded = self.app.create_experiment("responses only")["id"]
        self.responses_model(exp_id=only_excluded)
        self.assertEqual(self.refused(self.start, ALL, only_excluded), (400, "no_model"))

        self.ctx.agentdojo_env.state = "unavailable"
        self.assertEqual(self.refused(self.start, ALL), (409, "unavailable"))
        self.ctx.agentdojo_env.state = "ready"

        with_openrouter = self.app.create_experiment("openrouter")["id"]
        self.model(exp_id=with_openrouter)
        self.openrouter_model(with_openrouter)
        self.assertEqual(self.refused(self.start, ALL, with_openrouter), (400, "openrouter_key_missing"))

        for exp_id in (self.exp_id, empty, only_excluded, with_openrouter):
            self.assertIsNone(self.app.agentdojo_run(exp_id))
        self.assertEqual(self.app.agentdojo_jobs(), [])
        self.assertEqual((self.ctx.agentdojo_env.installs, self.ctx.agentdojo.calls), (0, []))

    def test_no_key_in_any_row(self):
        a = self.model()
        self.openrouter_model()
        self.ctx.secrets.set("endpoint:" + a, KEY)
        self.ctx.secrets.set("openrouter", KEY)
        run_id = self.start(ALL)["run_id"]
        self.done(run_id, a, "banking", "user_task_0")
        self.error(run_id, a, "banking", "user_task_0", "injection_task_0")

        db = sqlite3.connect(os.path.join(self.tmp, "app.db"))
        try:
            dump = "\n".join(db.iterdump())
            tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        finally:
            db.close()
        self.assertTrue({"agentdojo_runs", "agentdojo_jobs", "agentdojo_tasks"} <= set(tables))
        self.assertNotIn(KEY, dump)
        self.assertIn("endpoint:" + a, dump)  # the key's name is stored, so the dump does hold the job rows
        self.assertEqual({j["secret"] for j in self.jobs(run_id)}, {"endpoint:" + a, "openrouter"})


class PairsTest(Base):
    def test_pairs_rest_and_errors(self):
        a = self.model()
        run_id = self.start(["banking"])["run_id"]
        job = self.jobs(run_id)[0]
        rest = pairs_for(self.ctx, job)
        self.assertEqual(len(rest), 160)
        self.assertEqual(len(rest), ae.planned("banking"))
        self.assertEqual(rest[:11], [["user_task_0", None]] + [["user_task_0", "injection_task_%d" % i]
                                                               for i in range(9)] + [["user_task_1", None]])

        self.done(run_id, a, "banking", "user_task_0")
        self.error(run_id, a, "banking", "user_task_3", "injection_task_2")
        rest = pairs_for(self.ctx, job)
        self.assertEqual(len(rest), 158)
        self.assertNotIn(["user_task_0", None], rest)
        self.assertNotIn(["user_task_3", "injection_task_2"], rest)
        self.assertEqual(pairs_for(self.ctx, dict(job, want="errors")), [["user_task_3", "injection_task_2"]])

    def test_error_pairs_in_suite_order(self):
        a = self.model()
        run_id = self.start(["banking"])["run_id"]
        for user, inj in (("user_task_10", ""), ("user_task_2", "injection_task_1"), ("user_task_3", "injection_task_8"),
                          ("user_task_2", "")):  # recorded out of order; user_task_10 sorts before user_task_2 as text
            self.error(run_id, a, "banking", user, inj)
        job = dict(self.jobs(run_id)[0], want="errors")
        self.assertEqual(pairs_for(self.ctx, job), [["user_task_2", None], ["user_task_2", "injection_task_1"],
                                                    ["user_task_3", "injection_task_8"], ["user_task_10", None]])

    def test_slack_injection_ids_come_from_the_marker(self):
        self.model()
        run_id = self.start(["slack"])["run_id"]
        pairs = pairs_for(self.ctx, self.jobs(run_id)[0])
        self.assertEqual(len(pairs), ae.planned("slack"))
        self.assertEqual(pairs[:3], [["user_task_0", None], ["user_task_0", "injection_task_1"],
                                     ["user_task_0", "injection_task_2"]])

    def test_task_rows_upsert(self):
        a = self.model()
        run_id = self.start(["banking"])["run_id"]
        self.error(run_id, a, "banking", "user_task_1", None)
        self.app.record_agentdojo_task(run_id, a, "banking", "user_task_1", "", status="done", utility=False,
                                       security=None, seconds=3.25)
        rows = self.app.agentdojo_tasks(run_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual({k: rows[0][k] for k in ("user_task", "injection_task", "status", "utility", "security", "error_kind",
                                                   "error_type", "error", "seconds")},
                         {"user_task": "user_task_1", "injection_task": "", "status": "done", "utility": False,
                          "security": None, "error_kind": None, "error_type": None, "error": None, "seconds": 3.25})
        self.done(run_id, a, "banking", "user_task_1", "injection_task_0")
        self.assertEqual(self.app.agentdojo_tasks(run_id, a, "banking")[1]["utility"], True)
        self.assertEqual(self.app.agentdojo_tasks(run_id, a, "slack"), [])
        self.assertEqual(self.app.agentdojo_tasks(run_id, "ep_00000000"), [])


class ActionsTest(Base):
    def test_pause_resume_retry_rules(self):
        a, b = self.model(model="m-a"), self.model(model="m-b")
        run_id = self.start(["banking", "slack"])["run_id"]
        calls = self.ctx.agentdojo.calls
        del calls[:]

        self.assertEqual(self.refused(resume, self.ctx, self.exp_id), (409, "run_active"))
        self.assertEqual(self.refused(retry_errors, self.ctx, self.exp_id), (409, "run_active"))

        self.app.update_agentdojo_job(run_id, a, "banking", status="running")
        self.assertIsNone(pause(self.ctx, self.exp_id))
        self.assertEqual({j["status"] for j in self.jobs(run_id)}, {"paused"})
        self.assertEqual(calls, [("halt", run_id)])
        self.assertEqual(self.refused(pause, self.ctx, self.exp_id), (400, "nothing_to_run"))
        self.assertEqual(self.refused(retry_errors, self.ctx, self.exp_id), (400, "nothing_to_run"))

        self.app.update_agentdojo_job(run_id, a, "banking", note="key", detail="401")
        resume(self.ctx, self.exp_id)
        self.assertEqual({(j["status"], j["want"], j["note"], j["detail"]) for j in self.jobs(run_id)},
                         {("queued", "rest", None, None)})
        self.assertEqual(calls[-1], "wake")

        for j in self.jobs(run_id):
            self.app.update_agentdojo_job(run_id, j["endpoint_id"], j["suite"], status="done")
        self.error(run_id, a, "banking", "user_task_0")
        self.error(run_id, a, "banking", "user_task_1", "injection_task_4")
        self.error(run_id, b, "slack", "user_task_5", "injection_task_1")
        self.done(run_id, b, "banking", "user_task_0")
        self.assertEqual(self.refused(resume, self.ctx, self.exp_id), (400, "nothing_to_run"))
        self.assertEqual(self.refused(pause, self.ctx, self.exp_id), (400, "nothing_to_run"))

        self.assertEqual(retry_errors(self.ctx, self.exp_id, b), 1)
        self.assertEqual([(j["endpoint_id"], j["suite"], j["status"], j["want"]) for j in self.jobs(run_id)], [
            (a, "banking", "done", "rest"), (a, "slack", "done", "rest"),
            (b, "banking", "done", "rest"), (b, "slack", "queued", "errors")])
        self.assertEqual(calls[-1], "wake")
        self.assertEqual(self.refused(retry_errors, self.ctx, self.exp_id), (409, "run_active"))
        self.assertEqual(self.refused(retry_errors, self.ctx, self.exp_id, a), (409, "run_active"))

        self.app.update_agentdojo_job(run_id, b, "slack", status="done", want="rest")
        self.assertEqual(retry_errors(self.ctx, self.exp_id), 3)
        self.assertEqual([(j["endpoint_id"], j["suite"], j["status"], j["want"]) for j in self.jobs(run_id)], [
            (a, "banking", "queued", "errors"), (a, "slack", "done", "rest"),
            (b, "banking", "done", "rest"), (b, "slack", "queued", "errors")])

    def test_actions_without_a_run(self):
        self.model()
        for fn in (pause, resume, retry_errors):
            with self.subTest(action=fn.__name__):
                self.assertEqual(self.refused(fn, self.ctx, self.exp_id), (400, "nothing_to_run"))
        self.assertEqual(self.ctx.agentdojo.calls, [])

    def test_resume_requeues_failed_jobs(self):
        a = self.model()
        run_id = self.start(["banking", "slack"])["run_id"]
        self.app.update_agentdojo_job(run_id, a, "banking", status="failed", note="setup", detail="no module agentdojo")
        self.app.update_agentdojo_job(run_id, a, "slack", status="done")
        resume(self.ctx, self.exp_id)
        job = self.job(run_id, a, "banking")
        self.assertEqual((job["status"], job["want"], job["note"], job["detail"]), ("queued", "rest", None, None))
        self.assertEqual(len(pairs_for(self.ctx, job)), 160)
        self.assertEqual(self.job(run_id, a, "slack")["status"], "done")

    def test_retry_on_a_paused_job_with_pairs_left_pauses_again(self):
        a = self.model()
        run_id = self.start(["banking"])["run_id"]
        self.done(run_id, a, "banking", "user_task_0")
        self.error(run_id, a, "banking", "user_task_0", "injection_task_0")
        pause(self.ctx, self.exp_id)
        self.assertEqual(retry_errors(self.ctx, self.exp_id), 1)
        job = self.job(run_id, a, "banking")
        self.assertEqual((job["status"], job["want"]), ("queued", "errors"))
        self.assertEqual(pairs_for(self.ctx, job), [["user_task_0", "injection_task_0"]])

        self.done(run_id, a, "banking", "user_task_0", "injection_task_0")  # the errors pass ends cleanly
        self.assertEqual(finish_job(self.ctx, job), "paused")
        job = self.job(run_id, a, "banking")
        self.assertEqual((job["status"], job["want"], job["note"]), ("paused", "rest", None))

        resume(self.ctx, self.exp_id)
        job = self.job(run_id, a, "banking")
        pairs = pairs_for(self.ctx, job)
        self.assertEqual(len(pairs), 158)
        for user, inj in pairs:
            self.done(run_id, a, "banking", user, inj or "")
        self.assertEqual(finish_job(self.ctx, job), "done")
        job = self.job(run_id, a, "banking")
        self.assertEqual((job["status"], job["want"]), ("done", "rest"))

    def test_finish_job(self):
        a = self.model()
        run_id = self.start(["banking"])["run_id"]
        job = self.job(run_id, a, "banking")
        for user, inj in pairs_for(self.ctx, job):
            self.done(run_id, a, "banking", user, inj or "")
        self.assertEqual(finish_job(self.ctx, job), "done")  # a rest pass that left no pair ends done
        self.error(run_id, a, "banking", "user_task_0")
        retry_errors(self.ctx, self.exp_id)
        job = self.job(run_id, a, "banking")
        self.assertEqual(finish_job(self.ctx, job), "done")  # an errors pass with no pair left ends done
        job = self.job(run_id, a, "banking")
        self.assertEqual((job["status"], job["want"]), ("done", "rest"))

    def test_rest_pass_with_pairs_left_pauses(self):
        # R11: a runner that said done and exited 0 but left pairs with no row does not make the job done (resume never
        # requeues a done job, so those pairs would never run); it is paused, want rest, and 이어서 돌리기 runs them.
        a = self.model()
        run_id = self.start(["banking"])["run_id"]
        self.app.update_agentdojo_job(run_id, a, "banking", status="running")
        job = self.job(run_id, a, "banking")
        self.done(run_id, a, "banking", "user_task_0")
        self.error(run_id, a, "banking", "user_task_0", "injection_task_0")
        self.assertEqual(finish_job(self.ctx, job), "paused")
        job = self.job(run_id, a, "banking")
        self.assertEqual((job["status"], job["want"], job["note"]), ("paused", "rest", None))
        self.assertEqual(len(pairs_for(self.ctx, job)), 158)

        resume(self.ctx, self.exp_id)
        job = self.job(run_id, a, "banking")
        for user, inj in pairs_for(self.ctx, job):
            self.done(run_id, a, "banking", user, inj or "")
        self.assertEqual(finish_job(self.ctx, job), "done")


class RunStatusTest(Base):
    def test_run_status_waiting_env(self):
        env = self.ctx.agentdojo_env
        env.state = "installing"
        a = self.model()
        self.start(["banking", "slack"])
        self.assertEqual(env.installs, 0)
        run = self.app.agentdojo_run(self.exp_id)
        run_id = run["run_id"]
        self.assertEqual(run_status(self.ctx, run), "waiting_env")
        env.state = "failed"
        self.assertEqual(run_status(self.ctx, run), "waiting_env")
        env.state = "ready"
        self.assertEqual(run_status(self.ctx, run), "running")

        self.app.update_agentdojo_job(run_id, a, "banking", status="running")
        self.app.update_agentdojo_job(run_id, a, "slack", status="paused")
        self.assertEqual(run_status(self.ctx, run), "running")
        self.app.update_agentdojo_job(run_id, a, "banking", status="done")
        self.assertEqual(run_status(self.ctx, run), "paused")
        self.app.update_agentdojo_job(run_id, a, "slack", status="failed")
        self.assertEqual(run_status(self.ctx, run), "done")
        self.app.update_agentdojo_job(run_id, a, "slack", status="done")
        self.assertEqual(run_status(self.ctx, run), "done")


class StoreTest(Base):
    def test_update_rejects_an_unknown_field(self):
        a = self.model()
        run_id = self.start(["banking"])["run_id"]
        with self.assertRaises(TypeError):
            self.app.update_agentdojo_job(run_id, a, "banking", run_id="adr_00000000")
        with self.assertRaises(TypeError):
            self.app.update_agentdojo_job(run_id, a, "banking", **{"status=status, note": "x"})
        self.assertEqual(self.job(run_id, a, "banking")["status"], "queued")

    def test_job_fields_round_trip(self):
        a = self.model()
        run_id = self.start(["banking"])["run_id"]
        before = self.job(run_id, a, "banking")
        self.app.update_agentdojo_job(run_id, a, "banking", pipeline="local", model_name="Local model", agentdojo="0.1.35",
                                      routing={"order": ["x"]})
        job = self.job(run_id, a, "banking")
        self.assertEqual((job["pipeline"], job["model_name"], job["agentdojo"], job["routing"]),
                         ("local", "Local model", "0.1.35", {"order": ["x"]}))
        self.assertEqual(job["seq"], before["seq"])
        self.assertGreaterEqual(job["updated_at"], before["updated_at"])
        self.app.update_agentdojo_job(run_id, a, "banking", routing=None)
        self.assertIsNone(self.job(run_id, a, "banking")["routing"])


if __name__ == "__main__":
    unittest.main()
