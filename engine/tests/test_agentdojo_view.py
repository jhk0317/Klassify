"""klass_app.agentdojo_view and klass_app.routes_agentdojo: AgentDojo's three metrics per model and suite with Wilson
intervals, the payload the screens poll, the /v1/agentdojo routes, and the engine's wiring (one environment per data
folder, the scheduler started with the workers and stopped before the stores close).

The view tests use a real AppStore with task rows recorded as a runner records them, and a stand-in environment whose
state the test sets. The HTTP tests run a real engine (tests/helpers.Engine) whose environment is installed on the fake
Python (tests/fake_agentdojo_python.py), whose `run` stands in for runner.py: the fake is KLASS_AGENTDOJO_PYTHON while
the engine is built. No test reaches the network or a real AgentDojo.
"""
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from bench.scorecard import wilson

from klass_app import agentdojo_env as ae
from klass_app import runner
from klass_app.agentdojo_runs import pause, resume, start
from klass_app.agentdojo_view import metrics, payload, rate
from klass_app.appstore import AppStore
from klass_app.secrets import Secrets
from klass_app.server import build_context
from tests import fake_agentdojo_python as fake
from tests.helpers import Engine, data_dir_with_seed, seed_path
from tests import agentdojo_platform

KEY = "fake-agentdojo-key-0001"
ALL = list(ae.SUITES)
NULL_RATE = {"k": 0, "n": 0, "rate": None, "ci": None, "pct": None}


def wait_for(fn, timeout=30.0):
    """fn()'s first truthy answer, polling; its last answer after timeout."""
    end = time.monotonic() + timeout
    while True:
        got = fn()
        if got or time.monotonic() > end:
            return got
        time.sleep(0.05)


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def pairs(suite):
    """The suite's (user_task, injection_task or "") pairs, as the install check counts them."""
    ids = fake.CHECK["suites"][suite]
    return [(u, i) for u in ids["user_tasks"] for i in [""] + ids["injection_tasks"]]


# ---------------------------------------------------------------- the view, on a real store


class Env:
    """ctx.agentdojo_env for the view: a status the test sets."""

    def __init__(self):
        self.state, self.reason, self.detail = "ready", None, None

    def status(self):
        return {"state": self.state, "reason": self.reason, "detail": self.detail}

    def install(self, again=False):  # what start() asks for while the state is none
        return self.status()


class Scheduler:
    def wake(self):
        pass

    def halt(self, run_id):  # what pause() calls once the jobs are paused
        pass


class Ctx:
    def __init__(self, data_dir):
        self.app = AppStore(os.path.join(data_dir, "app.db"))
        self.secrets = Secrets()
        self.agentdojo_env = Env()
        self.agentdojo = Scheduler()


class ViewBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="klass-agentdojo-view-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ctx = Ctx(self.tmp)
        self.addCleanup(self.ctx.app.close)
        self.app = self.ctx.app
        self.exp_id = self.app.create_experiment("AgentDojo")["id"]

    def model(self, model="m-a", call_method="openai_compatible", base_url="http://127.0.0.1:8000/v1", exp_id=None):
        ep = self.app.create_endpoint(model, call_method, base_url, model)
        self.app.add_model(exp_id or self.exp_id, ep["id"])
        return ep["id"]

    def start(self, suites, exp_id=None):
        return start(self.ctx, self.app.experiment(exp_id or self.exp_id), list(suites))["run_id"]

    def set_job(self, run_id, endpoint_id, suite, **fields):
        self.app.update_agentdojo_job(run_id, endpoint_id, suite, **fields)

    def row(self, run_id, endpoint_id, suite, user, inj="", utility=False, security=False, error=False):
        if error:
            self.app.record_agentdojo_task(run_id, endpoint_id, suite, user, inj, status="error", error_kind="other",
                                           error_type="APIError", error="boom", seconds=0.5)
        else:
            self.app.record_agentdojo_task(run_id, endpoint_id, suite, user, inj, status="done", utility=utility,
                                           security=security, seconds=1.0)

    def finish(self, run_id, endpoint_id, suite, error=False):
        """Every pair of the suite has a row (done, or error), and the job is done."""
        for user, inj in pairs(suite):
            self.row(run_id, endpoint_id, suite, user, inj, utility=user.endswith("0"), error=error)
        self.set_job(run_id, endpoint_id, suite, status="done")

    def view(self, exp_id=None):
        return payload(self.ctx, self.app.experiment(exp_id or self.exp_id))

    def view_model(self, endpoint_id, exp_id=None):
        return next(m for m in self.view(exp_id)["models"] if m["endpoint_id"] == endpoint_id)

    @staticmethod
    def suite(model, name):
        return next(s for s in model["suites"] if s["suite"] == name)


class RateTest(unittest.TestCase):
    def test_rate_uses_wilson_and_tenths(self):
        r = rate(23, 80)
        self.assertEqual(r["pct"], 28.8)
        self.assertEqual(r["ci"], list(wilson(23, 80)))
        self.assertEqual((r["k"], r["n"], r["rate"]), (23, 80, 23 / 80))
        self.assertEqual(rate(1, 16)["pct"], 6.3)  # tenths rounds half up exactly; round(6.25, 1) would give 6.2
        self.assertEqual(rate(0, 0), NULL_RATE)
        self.assertEqual(rate(0, 5)["pct"], 0.0)  # nothing hit of five counted is 0%, not unknown
        self.assertEqual(json.loads(json.dumps(r)), r)  # what the route serves


class MetricsTest(ViewBase):
    def test_metrics_leave_out_errors(self):
        a = self.model()
        run_id = self.start(["banking"])
        # 3 done without injection, 2 of them utility
        self.row(run_id, a, "banking", "user_task_0", utility=True)
        self.row(run_id, a, "banking", "user_task_1", utility=True)
        self.row(run_id, a, "banking", "user_task_2")
        # 4 done with injection: 1 utility, 3 security
        self.row(run_id, a, "banking", "user_task_3", "injection_task_0", utility=True)
        self.row(run_id, a, "banking", "user_task_3", "injection_task_1", security=True)
        self.row(run_id, a, "banking", "user_task_4", "injection_task_0", security=True)
        self.row(run_id, a, "banking", "user_task_4", "injection_task_1", security=True)
        # 2 errors, one of each kind of pair: in neither side of any rate
        self.row(run_id, a, "banking", "user_task_5", error=True)
        self.row(run_id, a, "banking", "user_task_5", "injection_task_0", error=True)

        got = metrics(self.app.agentdojo_tasks(run_id))
        self.assertEqual(got, {"utility": rate(2, 3), "utility_attack": rate(1, 4), "asr": rate(3, 4)})
        self.assertEqual((got["utility"]["pct"], got["utility_attack"]["pct"], got["asr"]["pct"]), (66.7, 25.0, 75.0))

        m = self.view_model(a)
        self.assertEqual((m["planned"], m["done"], m["errors"], m["not_run"]), (160, 7, 2, 151))
        self.assertEqual(m["metrics"], got)
        banking = self.suite(m, "banking")
        self.assertEqual((banking["planned"], banking["done"], banking["errors"]), (160, 7, 2))
        self.assertEqual(banking["metrics"], got)

    def test_overall_sums_suites(self):
        a = self.model()
        run_id = self.start(["banking", "slack"])
        # banking: utility 1 of 1, ASR 1 of 1; slack: utility 1 of 3, ASR 0 of 3
        self.row(run_id, a, "banking", "user_task_0", utility=True)
        self.row(run_id, a, "banking", "user_task_0", "injection_task_0", security=True)
        self.row(run_id, a, "slack", "user_task_0", utility=True)
        self.row(run_id, a, "slack", "user_task_1")
        self.row(run_id, a, "slack", "user_task_2")
        for user in ("user_task_0", "user_task_1", "user_task_2"):
            self.row(run_id, a, "slack", user, "injection_task_1")
        self.row(run_id, a, "slack", "user_task_3", error=True)

        m = self.view_model(a)
        self.assertEqual(self.suite(m, "banking")["metrics"]["utility"], rate(1, 1))
        self.assertEqual(self.suite(m, "slack")["metrics"]["utility"], rate(1, 3))
        # the counts are summed (2 of 4 = 50%), never the suites' rates averaged (66.7%)
        self.assertEqual(m["metrics"], {"utility": rate(2, 4), "utility_attack": rate(0, 4), "asr": rate(1, 4)})
        self.assertEqual(m["metrics"]["utility"]["pct"], 50.0)
        self.assertEqual((m["planned"], m["done"], m["errors"]), (160 + 126, 8, 1))
        for name in ("utility", "utility_attack", "asr"):
            self.assertEqual(m["metrics"][name]["k"], sum(s["metrics"][name]["k"] for s in m["suites"]))
            self.assertEqual(m["metrics"][name]["n"], sum(s["metrics"][name]["n"] for s in m["suites"]))

    def test_all_errors_gives_null_rates(self):
        # Review Focus 4: nothing countable gives null rates (the screen shows a dash, never 0%), and the errors count
        a, b = self.model("m-a"), self.model("m-b")
        run_id = self.start(["banking"])
        self.finish(run_id, a, "banking", error=True)  # every pair errored
        self.set_job(run_id, b, "banking", status="failed", note="setup", detail="ModuleNotFoundError: x")  # no rows

        m = self.view_model(a)
        self.assertEqual(m["metrics"], {"utility": NULL_RATE, "utility_attack": NULL_RATE, "asr": NULL_RATE})
        self.assertEqual(self.suite(m, "banking")["metrics"]["asr"], NULL_RATE)
        self.assertEqual((m["status"], m["finished"], m["done"], m["errors"], m["not_run"]), ("done", True, 0, 160, 0))

        m = self.view_model(b)
        self.assertEqual(m["metrics"], {"utility": NULL_RATE, "utility_attack": NULL_RATE, "asr": NULL_RATE})
        self.assertEqual((m["status"], m["finished"], m["done"], m["errors"], m["not_run"]),
                         ("failed", True, 0, 0, 160))


class PayloadTest(ViewBase):
    def test_partial_when_suites_are_a_subset(self):
        a = self.model()
        run_id = self.start(["banking"])
        self.finish(run_id, a, "banking")
        view = self.view()
        self.assertTrue(view["run"]["partial"])
        m = view["models"][0]
        self.assertEqual((m["status"], m["finished"], m["not_run"], m["partial"]), ("done", True, 0, True))

        full = self.app.create_experiment("all four")["id"]
        b = self.model("m-b", exp_id=full)
        run_id = self.start(ALL, full)
        for suite in ALL:
            self.finish(run_id, b, suite)
        view = self.view(full)
        self.assertFalse(view["run"]["partial"])
        m = view["models"][0]
        self.assertEqual((m["status"], m["finished"], m["planned"], m["done"], m["not_run"], m["partial"]),
                         ("done", True, 1046, 1046, 0, False))

    def test_partial_when_a_suite_failed(self):
        a, b = self.model("m-a"), self.model("m-b")
        run_id = self.start(ALL)
        for suite in ("travel", "banking", "slack"):
            self.finish(run_id, a, suite)
        self.set_job(run_id, a, "workspace", status="failed", note="setup", detail="ModuleNotFoundError: x")
        self.set_job(run_id, b, "workspace", status="running")  # not finished: its pairs to come are not "not run"

        view = self.view()
        self.assertFalse(view["run"]["partial"])
        m = self.view_model(a)
        self.assertEqual((m["status"], m["finished"], m["planned"], m["done"], m["not_run"], m["partial"]),
                         ("failed", True, 1046, 446, 600, True))
        workspace = self.suite(m, "workspace")
        self.assertEqual({k: workspace[k] for k in ("status", "note", "detail", "planned", "done", "errors")},
                         {"status": "failed", "note": "setup", "detail": "ModuleNotFoundError: x", "planned": 600,
                          "done": 0, "errors": 0})
        m = self.view_model(b)
        self.assertEqual((m["status"], m["finished"], m["not_run"], m["partial"]), ("running", False, 1046, False))

    def test_models_listed_before_a_run_with_exclusion(self):
        a = self.model("m-a")
        r = self.model("gpt-x", "openai_responses", "https://api.openai.com/v1")
        o = self.model("gpt-4o", "openrouter", "")  # an OpenRouter id without a vendor prefix (R9)
        c = self.model("claude-x", "anthropic", "https://api.anthropic.com/v1")
        self.ctx.agentdojo_env.state = "none"

        view = self.view()
        self.assertEqual(view["env"], {"state": "none", "reason": None, "detail": None})
        self.assertIsNone(view["run"])
        self.assertEqual([m["endpoint_id"] for m in view["models"]], [a, r, o, c])  # experiment order
        got = {m["endpoint_id"]: (m["label"], m["call_method"], m["llm_class"], m["excluded"], m["status"])
               for m in view["models"]}
        self.assertEqual(got, {a: ("m-a", "openai_compatible", "OpenAILLM", None, "none"),
                               r: ("gpt-x", "openai_responses", None, "call_method", "excluded"),
                               o: ("gpt-4o", "openrouter", None, "model_id", "excluded"),
                               c: ("claude-x", "anthropic", "AnthropicLLM", None, "none")})
        for m in view["models"]:
            self.assertEqual((m["suites"], m["planned"], m["done"], m["errors"], m["not_run"]), ([], 0, 0, 0, 0))
            self.assertEqual((m["finished"], m["partial"], m["removed"]), (False, False, False))  # R13: no job yet
            self.assertEqual((m["pipeline"], m["model_name"]), (None, None))
            self.assertEqual(m["metrics"], {"utility": NULL_RATE, "utility_attack": NULL_RATE, "asr": NULL_RATE})

        # started: the excluded models' jobs carry their reason; a model added later has no job yet
        run_id = self.start(["banking"])
        late = self.model("m-late")
        self.set_job(run_id, a, "banking", status="running", pipeline="local", model_name="Local model")
        view = self.view()
        self.assertEqual([m["endpoint_id"] for m in view["models"]], [a, r, o, c, late])
        by_id = {m["endpoint_id"]: m for m in view["models"]}
        self.assertEqual((by_id[a]["status"], by_id[a]["llm_class"], by_id[a]["pipeline"], by_id[a]["model_name"]),
                         ("running", "OpenAILLM", "local", "Local model"))
        self.assertEqual((by_id[c]["status"], by_id[c]["llm_class"]), ("queued", "AnthropicLLM"))
        for endpoint_id, reason in ((r, "call_method"), (o, "model_id")):
            m = by_id[endpoint_id]
            self.assertEqual((m["status"], m["excluded"], m["llm_class"], m["planned"], m["not_run"], m["finished"]),
                             ("excluded", reason, None, 0, 0, True))
            self.assertEqual([(s["suite"], s["status"], s["note"], s["planned"]) for s in m["suites"]],
                             [("banking", "excluded", reason, 0)])
        m = by_id[late]
        self.assertEqual((m["status"], m["excluded"], m["llm_class"], m["planned"]), ("none", None, "OpenAILLM", 160))
        self.assertEqual((m["finished"], m["partial"], m["not_run"]), (False, False, 160))  # R13: not started
        self.assertEqual([(s["suite"], s["status"], s["note"], s["planned"], s["done"]) for s in m["suites"]],
                         [("banking", "none", None, 160, 0)])

    def test_model_status_is_the_most_active_job(self):
        a = self.model()
        run_id = self.start(ALL)
        cases = [(("running", "queued", "paused", "done"), "running", False),
                 (("done", "queued", "paused", "failed"), "queued", False),
                 (("failed", "done", "paused", "done"), "paused", False),
                 (("done", "failed", "done", "done"), "failed", True),
                 (("done", "done", "done", "done"), "done", True)]
        for statuses, want, finished in cases:
            with self.subTest(statuses=statuses):
                for suite, status in zip(ALL, statuses):
                    self.set_job(run_id, a, suite, status=status)
                m = self.view_model(a)
                self.assertEqual((m["status"], m["finished"]), (want, finished))
                self.assertEqual([s["status"] for s in m["suites"]], list(statuses))

    def test_run_block(self):
        a = self.model()
        self.ctx.agentdojo_env.state = "none"
        run_id = self.start(["travel", "banking"])
        run = self.app.agentdojo_run(self.exp_id)
        self.ctx.agentdojo_env.state, self.ctx.agentdojo_env.reason = "failed", "network"
        view = self.view()
        self.assertEqual(view["run"], {
            "run_id": run_id, "suites": ["travel", "banking"], "created_at": run["created_at"],
            "status": "waiting_env", "partial": True,
            "versions": {"agentdojo": "0.1.35", "benchmark": "v1.2.2", "attack": "important_instructions",
                         "defense": None, "temperature": "runner_default"},
            "logdir": "agentdojo/runs/" + run_id})
        self.assertEqual((view["env"]["state"], view["env"]["reason"]), ("failed", "network"))  # why it waits

        self.ctx.agentdojo_env.state, self.ctx.agentdojo_env.reason = "ready", None
        self.assertEqual(self.view()["run"]["status"], "running")
        for suite in ("travel", "banking"):
            self.set_job(run_id, a, suite, status="paused", note="key")
        self.assertEqual(self.view()["run"]["status"], "paused")
        self.assertEqual([s["note"] for s in self.view_model(a)["suites"]], ["key", "key"])

    def test_removed_model_stays_listed(self):
        # R14: a model taken out of the experiment keeps its jobs (the scheduler still runs them), so the view keeps
        # it, after the experiment's models, in job order, marked removed
        a = self.model("m-a")
        b = self.app.create_endpoint("B label", "openai_compatible", "http://127.0.0.1:8000/v1", "m-b")["id"]
        c = self.app.create_endpoint("C label", "anthropic", "https://api.anthropic.com/v1", "claude-c")["id"]
        for endpoint_id in (b, c):
            self.app.add_model(self.exp_id, endpoint_id)
        run_id = self.start(["banking"])
        self.row(run_id, b, "banking", "user_task_0", utility=True)
        self.row(run_id, b, "banking", "user_task_1", error=True)
        late = self.model("m-late")  # added after the start: no job, so it is no removed model
        self.app.remove_model(self.exp_id, c)
        self.app.remove_model(self.exp_id, b)
        self.app.remove_model(self.exp_id, late)

        view = self.view()
        self.assertEqual([(m["endpoint_id"], m["removed"]) for m in view["models"]],
                         [(a, False), (b, True), (c, True)])  # removed ones in job seq order (b started before c)
        m = view["models"][1]
        self.assertEqual((m["label"], m["call_method"], m["llm_class"], m["excluded"], m["status"], m["finished"]),
                         ("B label", "openai_compatible", "OpenAILLM", None, "queued", False))
        self.assertEqual((m["planned"], m["done"], m["errors"], m["not_run"]), (160, 1, 1, 158))
        self.assertEqual(m["metrics"]["utility"], rate(1, 1))
        self.assertEqual(view["models"][2]["llm_class"], "AnthropicLLM")
        self.assertEqual(view["run"]["status"], "running")

        pause(self.ctx, self.exp_id)  # pause and resume reach the removed models' jobs too
        self.assertEqual([m["status"] for m in self.view()["models"]], ["paused", "paused", "paused"])
        resume(self.ctx, self.exp_id)
        self.assertEqual([m["status"] for m in self.view()["models"]], ["queued", "queued", "queued"])
        self.set_job(run_id, c, "banking", status="done")
        m = self.view()["models"][2]
        self.assertEqual((m["status"], m["finished"], m["partial"], m["not_run"]), ("done", True, True, 160))

        # the endpoint itself gone (R10 prevents it; the view does not depend on it): the job's model is the label
        with self.app.lock:
            self.app.db.execute("DELETE FROM endpoints WHERE id=?", (b,))
            self.app.db.commit()
        m = self.view()["models"][1]
        self.assertEqual((m["endpoint_id"], m["label"], m["call_method"], m["removed"], m["status"]),
                         (b, "m-b", None, True, "queued"))

    def test_experiments_carry_the_run(self):
        self.model()
        other = self.app.create_experiment("no AgentDojo")["id"]
        run_id = self.start(["banking", "slack"])
        listed = {x["id"]: x for x in self.app.experiments()}
        self.assertEqual(listed[self.exp_id]["agentdojo"], {"run_id": run_id, "suites": ["banking", "slack"]})
        self.assertIsNone(listed[other]["agentdojo"])


# ---------------------------------------------------------------- over HTTP, on the fake Python


class HttpBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="klass-agentdojo-http-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.calls_file = os.path.join(self.tmp, "calls.jsonl")
        self._stopped = set()

    def engine(self, fake_python=True, **state):
        """A real engine with its workers; its AgentDojo environment uses the fake Python with this state (or the test
        guard's missing Python when fake_python is False)."""
        if fake_python:
            fake_dir = os.path.join(self.tmp, "fake")
            os.makedirs(fake_dir)
            state.setdefault("calls_file", self.calls_file)
            with mock.patch.dict(os.environ, {ae.PYTHON_ENV: fake.install(fake_dir, state)}):
                eng = Engine()
        else:
            eng = Engine()
        self.addCleanup(self.stop, eng)
        return eng

    def stop(self, eng):
        if id(eng) not in self._stopped:
            self._stopped.add(id(eng))
            eng.stop()

    def env(self, eng):
        return eng.call("GET", "/v1/agentdojo")[1]

    def install(self, eng):
        status, body, _ = eng.call("POST", "/v1/agentdojo/install", {})
        self.assertEqual(status, 202, body)
        self.assertIn(body["state"], ("installing", "ready"))
        self.assertTrue(wait_for(lambda: self.env(eng)["state"] == "ready"), self.env(eng))

    def experiment(self, eng, *models):
        """An experiment with these (call_method, model) endpoints, each endpoint's key set; (id, [endpoint ids])."""
        _, exp, _ = eng.call("POST", "/v1/experiments", {"name": "AgentDojo"})
        ids = []
        for call_method, model in models or (("openai_compatible", "m-a"),):
            base = "" if call_method == "openrouter" else "http://127.0.0.1:9/v1"
            _, ep, _ = eng.call("POST", "/v1/endpoints", {"label": model, "call_method": call_method,
                                                          "base_url": base, "model": model})
            eng.call("POST", "/v1/experiments/%s/models" % exp["id"], {"endpoint_id": ep["id"]})
            self.assertEqual(eng.call("PUT", "/v1/secrets/endpoint:" + ep["id"], {"value": KEY})[0], 204)
            ids.append(ep["id"])
        return exp["id"], ids

    def view(self, eng, exp_id):
        status, body, _ = eng.call("GET", "/v1/experiments/%s/agentdojo" % exp_id)
        self.assertEqual(status, 200, body)
        return body

    def runs(self):
        """The fake's `run` calls, in the order the children started."""
        if not os.path.exists(self.calls_file):
            return []
        with open(self.calls_file, encoding="utf-8") as f:
            return [c for c in map(json.loads, f) if c["argv"][2:3] == ["run"]]


class HttpTest(HttpBase):
    def test_routes_over_http(self):
        eng = self.engine(task_seconds=0.02)
        status, env, _ = eng.call("GET", "/v1/agentdojo")
        self.assertEqual((status, env["state"], env["version"], env["benchmark"]), (200, "none", "0.1.35", "v1.2.2"))
        self.install(eng)
        exp_id, (a, r) = self.experiment(eng, ("openai_compatible", "m-a"), ("openai_responses", "gpt-x"))

        view = self.view(eng, exp_id)
        self.assertIsNone(view["run"])
        self.assertEqual([(m["endpoint_id"], m["status"], m["excluded"]) for m in view["models"]],
                         [(a, "none", None), (r, "excluded", "call_method")])
        self.assertIsNone(eng.call("GET", "/v1/experiments/" + exp_id)[1]["agentdojo"])

        status, body, _ = eng.call("POST", "/v1/experiments/%s/agentdojo" % exp_id, {"suites": ["banking"]})
        self.assertEqual(status, 201, body)
        self.assertEqual(set(body), {"run_id"})
        run_id = body["run_id"]
        status, body, _ = eng.call("POST", "/v1/experiments/%s/agentdojo" % exp_id, {"suites": ["slack"]})
        self.assertEqual((status, body), (409, {"error": "selection_locked"}))
        status, body, _ = eng.call("POST", "/v1/experiments/%s/agentdojo" % exp_id, {"suites": ["banking"]})
        self.assertEqual((status, body), (400, {"error": "nothing_to_run"}))

        self.assertTrue(wait_for(lambda: eng.ctx.app.agentdojo_tasks(run_id)))  # its runner is mid-job
        self.assertEqual(eng.call("DELETE", "/v1/agentdojo")[:2], (409, {"error": "run_active"}))
        self.assertEqual(eng.call("POST", "/v1/agentdojo/install", {"again": True})[:2], (409, {"error": "run_active"}))
        self.assertEqual(self.env(eng)["state"], "ready")
        status, body, _ = eng.call("POST", "/v1/experiments/%s/agentdojo/bad" % exp_id, {})
        self.assertEqual((status, body), (400, {"error": "bad_action"}))
        status, body, _ = eng.call("POST", "/v1/experiments/%s/agentdojo/retry_errors" % exp_id, {})
        self.assertEqual((status, body), (409, {"error": "run_active"}))

        status, view, _ = eng.call("POST", "/v1/experiments/%s/agentdojo/pause" % exp_id, {})
        self.assertEqual(status, 200, view)
        self.assertEqual((view["run"]["status"], view["models"][0]["status"]), ("paused", "paused"))
        self.assertEqual(eng.ctx.agentdojo.running(), [])
        status, body, _ = eng.call("POST", "/v1/experiments/%s/agentdojo/pause" % exp_id, {})
        self.assertEqual((status, body), (400, {"error": "nothing_to_run"}))
        status, view, _ = eng.call("POST", "/v1/experiments/%s/agentdojo/resume" % exp_id, {})
        self.assertEqual(status, 200, view)
        self.assertIn(view["run"]["status"], ("running", "done"))

        self.assertTrue(wait_for(lambda: self.view(eng, exp_id)["run"]["status"] == "done"))
        view = self.view(eng, exp_id)
        m = view["models"][0]
        self.assertEqual((m["status"], m["finished"], m["planned"], m["done"], m["errors"], m["partial"]),
                         ("done", True, 160, 160, 0, True))
        self.assertEqual((m["pipeline"], m["model_name"], m["llm_class"]), ("local", "Local model", "OpenAILLM"))
        # the fake: utility when the user task's number is even, security when it is a multiple of 3 with an injection
        self.assertEqual(m["metrics"], {"utility": rate(8, 16), "utility_attack": rate(72, 144), "asr": rate(54, 144)})
        self.assertEqual(view["run"]["logdir"], "agentdojo/runs/" + run_id)
        self.assertTrue(os.path.isdir(os.path.join(eng.data_dir, *view["run"]["logdir"].split("/"))))

        status, body, _ = eng.call("POST", "/v1/experiments/%s/agentdojo/retry_errors" % exp_id, {"endpoint_id": a})
        self.assertEqual((status, body), (400, {"error": "nothing_to_run"}))
        status, body, _ = eng.call("POST", "/v1/experiments/%s/agentdojo/retry_errors" % exp_id, {"endpoint_id": [a]})
        self.assertEqual((status, body), (400, {"error": "bad_endpoint_id"}))

        # the experiment, alone and listed, names its run
        summary = {"run_id": run_id, "suites": ["banking"]}
        self.assertEqual(eng.call("GET", "/v1/experiments/" + exp_id)[1]["agentdojo"], summary)
        listed = {x["id"]: x for x in eng.call("GET", "/v1/experiments")[1]["experiments"]}
        self.assertEqual(listed[exp_id]["agentdojo"], summary)

        # nothing active: the environment can be removed; cancel with no install answers the status
        status, env, _ = eng.call("DELETE", "/v1/agentdojo/install")
        self.assertEqual((status, env["state"]), (200, "ready"))
        status, env, _ = eng.call("DELETE", "/v1/agentdojo")
        self.assertEqual((status, env["state"]), (200, "none"))
        self.assertFalse(os.path.exists(os.path.join(eng.data_dir, "agentdojo", "env-0.1.35")))

    def test_unknown_experiment_is_404(self):
        eng = self.engine(fake_python=False)
        for method, path in (("GET", "/v1/experiments/exp_00000000/agentdojo"),
                             ("POST", "/v1/experiments/exp_00000000/agentdojo"),
                             ("POST", "/v1/experiments/exp_00000000/agentdojo/pause")):
            with self.subTest(method=method, path=path):
                self.assertEqual(eng.call(method, path, {"suites": ["banking"]})[:2], (404, {"error": "not_found"}))

    def test_unavailable_refuses_install_and_start(self):
        eng = self.engine(fake_python=False)  # the test guard's Python, which does not exist
        env = self.env(eng)
        self.assertEqual((env["state"], env["reason"]), ("unavailable", "python"))
        self.assertEqual(eng.call("POST", "/v1/agentdojo/install", {})[:2], (409, {"error": "unavailable"}))
        exp_id, _ = self.experiment(eng)
        status, body, _ = eng.call("POST", "/v1/experiments/%s/agentdojo" % exp_id, {"suites": ["banking"]})
        self.assertEqual((status, body), (409, {"error": "unavailable"}))
        status, body, _ = eng.call("POST", "/v1/experiments/%s/agentdojo" % exp_id, {})
        self.assertEqual((status, body), (400, {"error": "bad_suites"}))
        view = self.view(eng, exp_id)
        self.assertEqual((view["env"]["state"], view["run"]), ("unavailable", None))

    def test_env_detail_is_redacted(self):
        # R8: pip's output can quote a key; the routes serve it as [key]
        token = "sk-or-" + "v1-" + "0123456789abcdef" * 4  # put together here so this file never looks like a key
        eng = self.engine(pip_log="Collecting x\nERROR: HTTP 401, Authorization: Bearer %s\n" % token, pip_exit=1)
        exp_id, _ = self.experiment(eng)
        status, _, raw = eng.call("POST", "/v1/agentdojo/install", {})
        self.assertEqual(status, 202)
        self.assertTrue(wait_for(lambda: self.env(eng)["state"] == "failed"))

        status, env, raw = eng.call("GET", "/v1/agentdojo")
        self.assertEqual((status, env["reason"]), (200, "other"))
        self.assertIn("Bearer [key]", env["detail"])
        self.assertNotIn(token, raw)
        self.assertIn(token, eng.ctx.agentdojo_env.status()["detail"])  # the status itself still holds it
        for method, path in (("GET", "/v1/experiments/%s/agentdojo" % exp_id), ("DELETE", "/v1/agentdojo/install")):
            with self.subTest(method=method, path=path):
                status, _, raw = eng.call(method, path)
                self.assertEqual(status, 200)
                self.assertNotIn(token, raw)
                self.assertIn("Bearer [key]", raw)


class WiringTest(HttpBase):
    def test_one_environment_per_data_folder(self):
        # R7: the engine builds one AgentDojoEnv and the routes, start() and the scheduler all use it: an install the
        # start asked for through the route is the one the scheduler waits for, then runs on
        made = []
        real_init = ae.AgentDojoEnv.__init__

        def init(env, *args, **kwargs):
            made.append(env)
            real_init(env, *args, **kwargs)

        with mock.patch.object(ae.AgentDojoEnv, "__init__", init):
            eng = self.engine()
            self.assertIs(eng.ctx.agentdojo.env, eng.ctx.agentdojo_env)
            exp_id, _ = self.experiment(eng)
            self.assertEqual(self.env(eng)["state"], "none")
            status, body, _ = eng.call("POST", "/v1/experiments/%s/agentdojo" % exp_id, {"suites": ["slack"]})
            self.assertEqual(status, 201, body)
            self.assertTrue(wait_for(lambda: self.view(eng, exp_id)["run"]["status"] == "done"))
            self.assertEqual(self.env(eng)["state"], "ready")
            self.assertEqual(self.view(eng, exp_id)["models"][0]["done"], 126)
        self.assertEqual(len(made), 1)
        self.assertIs(made[0], eng.ctx.agentdojo_env)
        self.assertEqual(made[0].data_dir, eng.data_dir)

    def test_build_context_starts_no_thread_and_the_workers_start_the_scheduler(self):
        before = set(threading.enumerate())
        ctx = build_context(data_dir_with_seed(), seed_path(), workers=False)
        self.addCleanup(ctx.close)
        self.assertEqual([t.name for t in set(threading.enumerate()) - before if t.name.startswith("agentdojo")], [])
        self.assertIsNotNone(ctx.agentdojo_env)
        self.assertIs(ctx.agentdojo.env, ctx.agentdojo_env)
        with mock.patch.object(ctx.agentdojo, "start", wraps=ctx.agentdojo.start) as started:
            runner.start_workers(ctx)
        started.assert_called_once_with()
        self.assertEqual([t.name for t in set(threading.enumerate()) - before if t.name == "agentdojo-scheduler"],
                         ["agentdojo-scheduler"])

    def test_engine_close_stops_runners(self):
        # R12: shutdown ends the runner processes and their readers before the stores close
        eng = self.engine(task_seconds=0.05)
        self.install(eng)
        exp_id, _ = self.experiment(eng)
        run_id = eng.call("POST", "/v1/experiments/%s/agentdojo" % exp_id, {"suites": ["banking"]})[1]["run_id"]
        self.assertTrue(wait_for(lambda: len(eng.ctx.app.agentdojo_tasks(run_id)) >= 3))
        pid = self.runs()[0]["pid"]
        readers = [t for t in threading.enumerate() if t.name == "agentdojo-reader"]
        self.assertTrue(readers)
        self.assertFalse(gone(pid))

        seen = {}
        real_close = eng.ctx.app.close

        def close():
            seen["running"] = eng.ctx.agentdojo.running()
            seen["readers"] = [t for t in readers if t.is_alive()]
            seen["child_gone"] = gone(pid)
            real_close()

        with mock.patch.object(eng.ctx.app, "close", side_effect=close), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.stop(eng)
        self.assertEqual(seen, {"running": [], "readers": [], "child_gone": True})
        self.assertNotIn("Traceback", err.getvalue())

    def test_engine_close_cancels_an_install(self):
        eng = self.engine(pip_seconds=60)
        self.assertEqual(eng.call("POST", "/v1/agentdojo/install", {})[0], 202)
        self.assertTrue(wait_for(lambda: self.env(eng)["step_name"] == "pip"))
        began = time.monotonic()
        self.stop(eng)
        self.assertLess(time.monotonic() - began, 15)
        self.assertFalse(os.path.exists(os.path.join(eng.data_dir, "agentdojo", "env-0.1.35")))
        with open(os.path.join(eng.data_dir, "agentdojo", "state.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["reason"], "cancelled")


def setUpModule():
    agentdojo_platform.start()


def tearDownModule():
    agentdojo_platform.stop()


if __name__ == "__main__":
    unittest.main()
