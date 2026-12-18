"""The engine's Lambda routes and what they wire (phase 4, Task 10): check, GPU types with fit, endpoint, servings, the
orphan route, the quit plan, power and settings; the Lambda key that cannot be cleared while an instance bills; the
probe through the tunnel; and the Lambda info in the experiment payload.

Every test goes through a real engine HTTP server around a context from tests/lambda_fakes.py: the fake Lambda API, the
fake Hugging Face Hub and the fake ssh with the fake vLLM behind its tunnel. Nothing reaches a network or an instance.
"""
import os
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import quote

from klass_app import hf_check, lambda_ssh
from klass_app.server import make_server
from tests import fake_lambda_api
from tests.helpers import Engine
from tests.lambda_fakes import HF_TOKEN, LAMBDA_KEY, REPO, VLLM_KEY, LambdaFakes

A6000 = {"instance_type": "gpu_1x_a6000", "region": "us-west-1"}
FORBIDDEN = (LAMBDA_KEY, HF_TOKEN, VLLM_KEY, "203.0.113.", "jupyter")


class Served(Engine):
    """The engine's HTTP server around an existing context, which the test's LambdaFakes closes."""

    def __init__(self, ctx):
        self.token = "test-token-" + os.urandom(8).hex()
        self.ctx, self.data_dir = ctx, ctx.data_dir
        self.server = make_server(self.token, ctx)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class RoutesBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="klass-lambda-routes-")
        self.addCleanup(tmp.cleanup)
        self.fakes = LambdaFakes(os.path.realpath(tmp.name))
        self.addCleanup(self.fakes.close)
        self.ctx = self.fakes.ctx()
        self.mgr = self.ctx.lambda_mgr
        self.engine = Served(self.ctx)
        self.addCleanup(self.engine.stop)
        self.seen = []  # every body the routes answered, for the secrets check

    def call(self, method, path, body=None):
        status, got, raw = self.engine.call(method, path, body)
        self.seen.append(raw)
        return status, got

    def check(self, repo=REPO):
        status, got = self.call("POST", "/v1/lambda/check", {"repo": repo})
        self.assertEqual(status, 200, got)
        return got

    def make_endpoint(self, **overrides):
        check = self.check()
        body = {"repo": REPO, "revision": check["sha"], "max_model_len": 32768, "tool_call_parser": check["parser"],
                "parser_auto": True, "reasoning_parser": check["reasoning_parser"]}
        body.update(overrides)
        status, ep = self.call("POST", "/v1/lambda/endpoints", body)
        self.assertEqual(status, 201, ep)
        status, _ = self.call("PUT", "/v1/secrets/endpoint:" + ep["id"], {"value": VLLM_KEY})  # the app pushes it
        self.assertEqual(status, 204)
        return ep

    def serve(self, ep, purpose="batch", **kw):
        status, view = self.call("POST", "/v1/lambda/servings", dict(A6000, endpoint_id=ep["id"], purpose=purpose, **kw))
        self.assertEqual(status, 201, view)
        return view

    def until(self, serving_id, *statuses, timeout=20):
        def reached():
            row = self.ctx.app.serving(serving_id)
            return row if row["status"] in statuses else None
        return self.fakes.wait(reached, timeout)

    def ready_serving(self, purpose="batch"):
        ep = self.make_endpoint()
        view = self.serve(ep, purpose)
        self.until(view["id"], "ready")
        return ep, view


class FlowTest(RoutesBase):
    def test_check_then_types_then_endpoint_then_serving(self):
        check = self.check()
        self.assertEqual(check["min_context"], 29_620)
        self.assertEqual((check["repo"], check["blocks"]), (REPO, []))
        self.assertIn(REPO, self.mgr.checks)

        status, got = self.call("GET", "/v1/lambda/types?repo=%s&max_model_len=32768" % quote(REPO))
        self.assertEqual(status, 200, got)
        types = {t["name"]: t for t in got["types"]}
        self.assertTrue(got["fetched_at"])
        self.assertTrue(types["gpu_1x_a6000"]["default"])
        self.assertEqual([n for n, t in types.items() if t["default"]], ["gpu_1x_a6000"])
        self.assertEqual((types["gpu_1x_rtx6000"]["fit"], types["gpu_1x_rtx6000"]["why"]), ("no", "no_bf16"))
        self.assertEqual(types["gpu_1x_a6000"]["fit"], "fits")
        self.assertEqual(types["gpu_1x_a6000"]["prep_seconds"], hf_check.prep_seconds(check["weights_bytes"]))
        self.assertEqual(types["gpu_1x_a6000"]["price_cents_per_hour"], 109)

        ep = self.make_endpoint()
        cfg = ep["lambda"]
        self.assertEqual((cfg["repo"], cfg["revision"], cfg["max_model_len"], cfg["max_model_len_reduced"]),
                         (REPO, check["sha"], 32768, False))
        self.assertEqual((cfg["tool_call_parser"], cfg["dtype"], cfg["parser_auto"]), ("hermes", "bfloat16", True))
        self.assertEqual(ep["base_url"].split("://")[0], "lambda")

        # the types of an existing endpoint come from its stored row (F13), also after the cached check is gone
        self.mgr.checks.clear()
        status, again = self.call("GET", "/v1/lambda/types?endpoint_id=" + ep["id"])
        self.assertEqual(status, 200, again)
        self.assertEqual({t["name"]: t["fit"] for t in again["types"]}, {n: t["fit"] for n, t in types.items()})
        self.assertTrue(next(t for t in again["types"] if t["name"] == "gpu_1x_a6000")["default"])

        view = self.serve(ep)
        self.assertEqual((view["state"], view["gpu"], view["repo"]), ("launching", "A6000", REPO))
        self.until(view["id"], "ready")
        status, state = self.call("GET", "/v1/lambda")
        self.assertEqual(status, 200)
        self.assertEqual([s["state"] for s in state["servings"]], ["ready"])
        self.assertEqual(state["billing"]["count"], 1)

    def test_a_type_with_unknown_memory_is_listed_as_not_fitting(self):
        mystery = {"instance_type": {"name": "gpu_1x_mystery", "description": "Mystery accelerator",
                                     "gpu_description": "Mystery accelerator", "price_cents_per_hour": 99,
                                     "specs": {"gpus": 1}},
                   "regions_with_capacity_available": [{"name": "us-west-1", "description": "us-west-1"}]}
        self.fakes.edit_lambda(lambda s: s["types"].__setitem__("gpu_1x_mystery", mystery))
        check = self.check()
        for query in ("repo=%s&max_model_len=32768" % quote(REPO), "endpoint_id=" + self.make_endpoint()["id"]):
            status, got = self.call("GET", "/v1/lambda/types?" + query)
            self.assertEqual(status, 200, got)
            types = {t["name"]: t for t in got["types"]}
            odd = types["gpu_1x_mystery"]
            self.assertEqual((odd["fit"], odd["why"], odd["gpu_memory_gb"], odd["default"]),
                             ("no", "unknown_memory", None, False))
            self.assertEqual([n for n, t in types.items() if t["default"]], ["gpu_1x_a6000"])
        self.assertEqual(check["blocks"], [])

    def test_types_are_cached_ten_seconds(self):
        self.check()
        path = "/v1/lambda/types?repo=%s&max_model_len=32768" % quote(REPO)
        self.call("GET", path)
        self.call("GET", path)
        reads = [c for c in self.fakes.lambda_calls() if c["path"] == "/instance-types"]
        self.assertEqual(len(reads), 1)

    def test_types_without_max_model_len_default_to_the_models_max_context(self):
        # a 262144-token model: its default length does not fit 4 x 32k worth of cache on one H100 (R-P4-17)
        self.mgr.checks["big/long"] = {"repo": "big/long", "weights_bytes": 10 * 2**30, "kv_bytes_per_token": 327_680,
                                       "attention_heads": 64, "kv_heads": 8, "max_context": 262_144}
        fits = lambda q: next(t for t in self.call("GET", "/v1/lambda/types?repo=big%2Flong" + q)[1]["types"]
                              if t["name"] == "gpu_1x_h100_pcie")["fit"]
        self.assertEqual(fits("&max_model_len=32768"), "fits")
        self.assertNotEqual(fits(""), "fits")

    def test_types_refusals(self):
        self.assertEqual(self.call("GET", "/v1/lambda/types?repo=%s" % quote(REPO)),
                         (400, {"error": "check_first"}))
        self.check()
        self.ctx.secrets.set("lambda", None)
        self.assertEqual(self.call("GET", "/v1/lambda/types?repo=%s&max_model_len=32768" % quote(REPO)),
                         (400, {"error": "lambda_key_missing"}))
        self.assertEqual(self.call("GET", "/v1/lambda/types?endpoint_id=ep_00000000")[0], 404)

    def test_check_errors(self):
        self.assertEqual(self.call("POST", "/v1/lambda/check", {})[0], 400)
        status, got = self.call("POST", "/v1/lambda/check", {"repo": "nobody/no-such-model"})
        self.assertEqual((status, got["error"]), (404, "not_found"))

    def test_endpoint_refusals(self):
        status, got = self.call("POST", "/v1/lambda/endpoints", {"repo": REPO, "revision": "x", "max_model_len": 32768})
        self.assertEqual((status, got), (400, {"error": "check_first"}))
        check = self.check()
        body = {"repo": REPO, "revision": "another", "max_model_len": 32768}
        self.assertEqual(self.call("POST", "/v1/lambda/endpoints", body), (400, {"error": "check_first"}))
        body = {"repo": REPO, "revision": check["sha"], "max_model_len": 29_619}
        self.assertEqual(self.call("POST", "/v1/lambda/endpoints", body), (400, {"error": "context_too_short"}))
        body["max_model_len"] = check["max_context"] + 1
        self.assertEqual(self.call("POST", "/v1/lambda/endpoints", body), (400, {"error": "context_too_long"}))
        self.assertEqual(self.call("POST", "/v1/lambda/endpoints", {"repo": REPO, "revision": check["sha"]})[0], 400)

    def test_endpoint_with_a_shorter_context_is_marked_reduced(self):
        ep = self.make_endpoint(max_model_len=30_000)
        self.assertEqual((ep["lambda"]["max_model_len"], ep["lambda"]["max_model_len_reduced"]), (30_000, True))


class ServingRoutesTest(RoutesBase):
    def test_serving_routes_refuse(self):
        ep = self.make_endpoint()
        post = lambda **kw: self.call("POST", "/v1/lambda/servings", dict(A6000, **kw))
        self.assertEqual(post(endpoint_id="ep_00000000"), (404, {"error": "endpoint_not_found"}))
        _, api = self.call("POST", "/v1/endpoints", {"label": "x", "call_method": "openai_compatible",
                                                     "base_url": "http://127.0.0.1:9/v1", "model": "m"})
        self.assertEqual(post(endpoint_id=api["id"]), (400, {"error": "not_lambda"}))
        self.assertEqual(post(endpoint_id=ep["id"], purpose="forever"), (400, {"error": "bad_purpose"}))
        self.assertEqual(post(endpoint_id=ep["id"], instance_type="gpu_1x_nothing"), (400, {"error": "bad_instance_type"}))
        self.assertEqual(post(endpoint_id=ep["id"], instance_type="gpu_1x_h100_sxm5"), (409, {"error": "no_capacity"}))
        self.assertEqual(self.fakes.instances(), {})  # nothing was made by any refusal

        self.ctx.secrets.set("endpoint:" + ep["id"], None)
        self.assertEqual(post(endpoint_id=ep["id"]), (400, {"error": "vllm_key_missing"}))
        self.ctx.secrets.set("endpoint:" + ep["id"], VLLM_KEY)
        self.assertEqual(self.call("PUT", "/v1/secrets/lambda", {"value": None})[0], 204)
        self.assertEqual(post(endpoint_id=ep["id"]), (400, {"error": "lambda_key_missing"}))
        self.assertEqual(self.call("PUT", "/v1/secrets/lambda", {"value": LAMBDA_KEY})[0], 204)

        first = post(endpoint_id=ep["id"], purpose="batch")
        self.assertEqual(first[0], 201)
        status, got = post(endpoint_id=ep["id"], purpose="batch")
        self.assertEqual((status, got["error"]), (409, "serving_live"))
        self.assertEqual(got["serving"]["id"], first[1]["id"])
        self.until(first[1]["id"], "ready")
        launches = [c for c in self.fakes.lambda_calls() if c["path"] == "/instance-operations/launch"]
        self.assertEqual(len(launches), 1)  # the refused second one asked Lambda for nothing

    def test_lambda_failing_is_a_502(self):
        ep = self.make_endpoint()
        self.fakes.stop_lambda()
        status, got = self.call("POST", "/v1/lambda/servings", dict(A6000, endpoint_id=ep["id"]))
        self.assertEqual((status, got), (502, {"error": "unreachable"}))
        self.assertEqual(self.call("GET", "/v1/lambda/types?endpoint_id=" + ep["id"]), (502, {"error": "unreachable"}))

    def test_retry_keep_and_terminate(self):
        ep = self.make_endpoint()
        for path in ("/retry", "/keep"):
            self.assertEqual(self.call("POST", "/v1/lambda/servings/sv_00000000" + path), (404, {"error": "serving_not_found"}))
        self.assertEqual(self.call("DELETE", "/v1/lambda/servings/sv_00000000"), (404, {"error": "serving_not_found"}))
        view = self.serve(ep)
        self.until(view["id"], "ready")
        self.assertEqual(self.call("POST", "/v1/lambda/servings/%s/retry" % view["id"]), (400, {"error": "not_failed"}))
        status, kept = self.call("POST", "/v1/lambda/servings/%s/keep" % view["id"])
        self.assertEqual((status, kept["id"]), (200, view["id"]))
        self.assertIsNotNone(self.ctx.app.serving(view["id"])["idle_since"])

        status, got = self.call("DELETE", "/v1/lambda/servings/" + view["id"])
        self.assertEqual(status, 200, got)
        self.assertEqual((got["serving"]["state"], got["serving"]["billable"]), ("ended", False))
        row = self.ctx.app.serving(view["id"])
        self.assertEqual((row["status"], row["end_reason"]), ("ended", "user"))
        self.assertEqual(self.fakes.instances(), {})

    def test_terminate_while_launching_is_stopped(self):
        ep = self.make_endpoint()
        self.fakes.set_step("download", seconds=3.0)  # step 5 takes a while, so the serving is mid-launch
        view = self.serve(ep)
        self.until(view["id"], "downloading")
        status, got = self.call("DELETE", "/v1/lambda/servings/" + view["id"])
        self.assertEqual(status, 200, got)
        self.assertEqual(self.ctx.app.serving(view["id"])["end_reason"], "stopped")

    def test_failed_terminate_is_a_502_with_the_serving(self):
        ep, view = self.ready_serving()
        self.fakes.stop_lambda()
        status, got = self.call("DELETE", "/v1/lambda/servings/" + view["id"])
        self.assertEqual((status, got["error"]), (502, "terminate_failed"))
        self.assertEqual(got["serving"]["id"], view["id"])
        self.assertEqual(got["serving"]["state"], "terminating")
        self.assertTrue(got["serving"]["billable"])
        row = self.ctx.app.serving(view["id"])
        self.assertEqual((row["status"], row["terminate_pending"]), ("terminating", True))

    def test_orphan_route(self):
        install = lambda_ssh.install_id(self.fakes.data_dir)
        kind = fake_lambda_api.FIXTURE_TYPES["gpu_1x_a6000"]["instance_type"]

        def add(state):
            for iid, tags in (("fake-orphan-0001", [{"key": "klassify-install", "value": install}]),
                              ("fake-other-0001", [{"key": "owner", "value": "someone"}])):
                state["instances"][iid] = {"id": iid, "name": iid, "region": {"name": "us-west-1"},
                                           "instance_type": dict(kind), "tags": tags, "ip": "203.0.113.200",
                                           "launched_at": time.time()}
        self.fakes.edit_lambda(add)
        missing = (404, {"error": "instance_not_found"})
        self.assertEqual(self.call("DELETE", "/v1/lambda/instances/fake-other-0001"), missing)  # not this install's
        self.assertEqual(self.call("DELETE", "/v1/lambda/instances/fake-nothing-0001"), missing)
        self.assertEqual(set(self.fakes.instances()), {"fake-orphan-0001", "fake-other-0001"})
        self.mgr.start()
        self.fakes.wait(lambda: [n for n in self.call("GET", "/v1/lambda")[1]["notices"] if n["kind"] == "orphan"])
        self.assertEqual(self.call("DELETE", "/v1/lambda/instances/fake-orphan-0001")[0], 204)
        self.assertEqual(set(self.fakes.instances()), {"fake-other-0001"})
        self.assertEqual([n for n in self.call("GET", "/v1/lambda")[1]["notices"] if n["kind"] == "orphan"], [])

    def test_orphan_a_serving_knows_is_refused(self):
        ep, view = self.ready_serving()
        iid = self.ctx.app.serving(view["id"])["instance_id"]
        self.assertEqual(self.call("DELETE", "/v1/lambda/instances/" + iid), (404, {"error": "instance_not_found"}))
        self.assertIn(iid, self.fakes.instances())

    def test_orphan_when_lambda_is_down(self):
        install = lambda_ssh.install_id(self.fakes.data_dir)
        kind = fake_lambda_api.FIXTURE_TYPES["gpu_1x_a6000"]["instance_type"]
        self.fakes.edit_lambda(lambda s: s["instances"].__setitem__("fake-orphan-0001", {
            "id": "fake-orphan-0001", "name": "o", "region": {"name": "us-west-1"}, "instance_type": dict(kind),
            "tags": [{"key": "klassify-install", "value": install}], "ip": "203.0.113.200", "launched_at": time.time()}))
        self.fakes.stop_lambda()
        self.assertEqual(self.call("DELETE", "/v1/lambda/instances/fake-orphan-0001"), (502, {"error": "terminate_failed"}))
        self.fakes.start_lambda()
        self.assertIn("fake-orphan-0001", self.fakes.instances())

    def test_notice_route(self):
        self.assertEqual(self.call("DELETE", "/v1/lambda/notices/orphan-x"), (404, {"error": "notice_not_found"}))
        self.mgr._add_notice("orphan", instance={"id": "fake-1", "instance_type": "gpu_1x_a6000"})
        self.assertEqual(self.call("DELETE", "/v1/lambda/notices/orphan-fake-1")[0], 204)
        self.assertEqual(self.call("GET", "/v1/lambda")[1]["notices"], [])

    def test_quit_plan_route(self):
        self.assertEqual(self.call("GET", "/v1/lambda/quit-plan")[1]["action"], "none")
        ep, view = self.ready_serving()
        status, plan = self.call("GET", "/v1/lambda/quit-plan")
        self.assertEqual((status, plan["action"], plan["count"], plan["gpu"]), (200, "terminate", 1, "A6000"))
        self.assertEqual(plan["cents_per_hour"], 109)
        self.assertEqual(self.call("POST", "/v1/lambda/quit", {"action": "sideways"}), (400, {"error": "bad_action"}))
        self.assertEqual(self.call("POST", "/v1/lambda/quit", {"action": "terminate"}), (200, {"ok": True}))
        self.assertEqual(self.ctx.app.serving(view["id"])["end_reason"], "quit")
        self.assertEqual(self.fakes.instances(), {})
        self.assertEqual(self.call("GET", "/v1/lambda/quit-plan")[1]["action"], "none")

    def test_power_and_settings_routes(self):
        self.assertEqual(self.call("POST", "/v1/lambda/power", {"event": "nap"}), (400, {"error": "bad_event"}))
        self.assertEqual(self.call("POST", "/v1/lambda/power", {"event": "resume"}), (200, {"ok": True}))
        status, settings = self.call("POST", "/v1/lambda/settings", {"idle_minutes": 10})
        self.assertEqual((status, settings["idle_minutes"]), (200, 10))
        self.assertEqual(self.call("GET", "/v1/lambda")[1]["settings"]["idle_minutes"], 10)
        self.assertEqual(self.call("POST", "/v1/lambda/settings", {"idle_minutes": 7}), (400, {"error": "bad_setting"}))
        ep, view = self.ready_serving()
        self.assertEqual(self.call("POST", "/v1/lambda/power", {"event": "suspend"}), (200, {"ok": True}))
        self.assertEqual(self.ctx.app.serving(view["id"])["end_reason"], "sleep")


class KeyTest(RoutesBase):
    def test_lambda_key_change_refused_while_billing(self):
        ep, view = self.ready_serving()
        put = lambda value: self.call("PUT", "/v1/secrets/lambda", {"value": value})
        self.assertEqual(put(None), (409, {"error": "lambda_instance_on"}))
        self.assertEqual(put("fake-other-key-" + "0002"), (409, {"error": "lambda_instance_on"}))
        self.assertEqual(self.ctx.secrets.get("lambda"), LAMBDA_KEY)
        self.assertEqual(put(LAMBDA_KEY)[0], 204)
        self.assertEqual(self.call("DELETE", "/v1/lambda/servings/" + view["id"])[0], 200)
        self.assertEqual(put(None)[0], 204)
        self.assertIsNone(self.ctx.secrets.get("lambda"))

    def put_key(self, value):
        return self.call("PUT", "/v1/secrets/lambda", {"value": value})

    def test_a_launch_reserved_before_its_row_refuses_a_key_change(self):  # I3
        ep = self.make_endpoint()
        self.fakes.edit_lambda(lambda s: s.update(delays={"/instance-types": 1.5}))  # launch() reads them after it reserves
        launched = []
        worker = threading.Thread(target=lambda: launched.append(self.serve(ep)))
        worker.start()
        self.addCleanup(worker.join, 10)
        self.fakes.wait(lambda: None in self.mgr._by_endpoint.values())
        self.assertEqual(self.ctx.app.servings(ep["id"]), [])  # no row yet: only the reservation says it may bill
        self.assertTrue(self.mgr.bills_or_may())
        self.assertEqual(self.put_key("fake-other-key-" + "0002"), (409, {"error": "lambda_instance_on"}))
        self.assertEqual(self.put_key(None), (409, {"error": "lambda_instance_on"}))
        self.assertEqual(self.ctx.secrets.get("lambda"), LAMBDA_KEY)
        worker.join(10)
        self.fakes.edit_lambda(lambda s: s.update(delays={}))
        self.until(launched[0]["id"], "ready")
        self.assertEqual(self.call("DELETE", "/v1/lambda/servings/" + launched[0]["id"])[0], 200)
        self.assertFalse(self.mgr.bills_or_may())
        self.assertEqual(self.put_key(None)[0], 204)

    def test_a_launch_request_in_flight_refuses_a_key_change(self):  # I3: step 1 has a row but no instance yet
        ep = self.make_endpoint()
        self.fakes.edit_lambda(lambda s: s.update(delays={"/instance-operations/launch": 1.5}))
        view = self.serve(ep)
        self.fakes.wait(lambda: self.mgr._live[view["id"]].busy)  # the launch request is out, its answer delayed
        self.assertIsNone(self.ctx.app.serving(view["id"])["instance_id"])
        self.assertEqual(self.put_key("fake-other-key-" + "0002"), (409, {"error": "lambda_instance_on"}))
        self.fakes.edit_lambda(lambda s: s.update(delays={}))
        self.until(view["id"], "ready")
        self.assertEqual(self.call("DELETE", "/v1/lambda/servings/" + view["id"])[0], 200)
        self.assertEqual(self.put_key("fake-other-key-" + "0002")[0], 204)

    def test_an_orphan_notice_refuses_a_key_change(self):  # I3: another account's key would make the orphan a 404
        install = lambda_ssh.install_id(self.fakes.data_dir)
        kind = fake_lambda_api.FIXTURE_TYPES["gpu_1x_a6000"]["instance_type"]
        self.fakes.edit_lambda(lambda s: s["instances"].__setitem__("fake-orphan-0001", {
            "id": "fake-orphan-0001", "name": "fake-orphan-0001", "region": {"name": "us-west-1"},
            "instance_type": dict(kind), "tags": [{"key": "klassify-install", "value": install}],
            "ip": "203.0.113.201", "launched_at": time.time()}))
        self.mgr.start()
        notice = self.fakes.wait(lambda: next((n for n in self.call("GET", "/v1/lambda")[1]["notices"]
                                               if n["kind"] == "orphan"), None))
        self.assertEqual(self.ctx.app.servings(live=True), [])
        self.assertEqual(self.put_key("fake-other-key-" + "0002"), (409, {"error": "lambda_instance_on"}))
        self.assertEqual(self.put_key(None), (409, {"error": "lambda_instance_on"}))
        self.assertEqual(self.ctx.secrets.get("lambda"), LAMBDA_KEY)
        self.assertEqual(self.call("DELETE", "/v1/lambda/instances/fake-orphan-0001")[0], 204)
        self.assertNotIn(notice["id"], [n["id"] for n in self.call("GET", "/v1/lambda")[1]["notices"]])
        self.assertEqual(self.put_key("fake-other-key-" + "0002")[0], 204)

    def test_a_key_change_passes_with_nothing_billing(self):  # I3
        self.make_endpoint()
        self.assertFalse(self.mgr.bills_or_may())
        self.assertEqual(self.put_key("fake-other-key-" + "0002")[0], 204)
        self.assertEqual(self.put_key(None)[0], 204)
        self.assertIsNone(self.ctx.secrets.get("lambda"))

    def test_the_first_push_always_passes(self):
        self.ctx.secrets.set("lambda", None)
        self.assertEqual(self.call("PUT", "/v1/secrets/lambda", {"value": "fake-new-key-" + "0003"})[0], 204)

    def test_no_secret_in_any_lambda_payload(self):
        ep, view = self.ready_serving(purpose="connect")
        self.fakes.wait(lambda: self.ctx.app.probe(self.ctx.app.serving(view["id"])["probe_id"])["status"] != "running", 30)
        exp = self.call("POST", "/v1/experiments", {"name": "e"})[1]
        self.call("POST", "/v1/experiments/%s/models" % exp["id"], {"endpoint_id": ep["id"]})
        for path in ("/v1/lambda", "/v1/lambda/quit-plan", "/v1/lambda/types?endpoint_id=" + ep["id"],
                     "/v1/experiments/" + exp["id"], "/v1/endpoints"):
            self.assertEqual(self.call("GET", path)[0], 200, path)
        self.call("POST", "/v1/lambda/servings/%s/keep" % view["id"])
        self.call("DELETE", "/v1/lambda/servings/" + view["id"])
        self.assertGreater(len(self.seen), 10)
        for raw in self.seen:
            for secret in FORBIDDEN:
                self.assertNotIn(secret, raw)


class ProbeTest(RoutesBase):
    def probe(self, ep):
        status, probe = self.call("POST", "/v1/probes", {"endpoint_id": ep["id"]})
        self.assertEqual(status, 201)
        return self.fakes.wait(lambda: (lambda p: p if p["status"] != "running" else None)(
            self.ctx.app.probe(probe["id"])), 30)

    def test_probe_of_lambda_endpoint_uses_the_tunnel(self):
        ep, view = self.ready_serving()
        before = len(self.fakes.vllm_calls())
        probe = self.probe(ep)
        self.assertEqual(probe["status"], "done")
        self.assertTrue(probe["result"]["ok"])
        calls = self.fakes.vllm_calls()[before:]
        self.assertTrue([c for c in calls if c["path"] == "/v1/chat/completions"])
        self.assertEqual({c["auth"] for c in calls if c["path"] == "/v1/chat/completions"}, {"Bearer " + VLLM_KEY})

    def test_probe_when_not_ready_errors_with_code(self):
        ep = self.make_endpoint()
        probe = self.probe(ep)
        self.assertEqual((probe["status"], probe["result"]), ("error", {"error": "lambda_not_ready"}))


class PayloadTest(RoutesBase):
    def experiment_with(self, ep):
        exp = self.call("POST", "/v1/experiments", {"name": "e"})[1]
        self.assertEqual(self.call("POST", "/v1/experiments/%s/models" % exp["id"], {"endpoint_id": ep["id"]})[0], 200)
        return exp["id"]

    def model(self, exp):
        status, got = self.call("GET", "/v1/experiments/" + exp)
        self.assertEqual(status, 200)
        return got["models"][0]

    def test_experiment_payload_has_lambda_info(self):
        ep = self.make_endpoint()
        exp = self.experiment_with(ep)
        off = self.model(exp)["lambda"]
        self.assertEqual((off["state"], off["gpu"], off["price_cents_per_hour"], off["idle_ends_at"]),
                         ("off", None, None, None))
        self.assertEqual(off["prep_seconds"], hf_check.prep_seconds(ep["lambda"]["weights_bytes"]))
        self.assertIsNone(off["median_seconds"])

        view = self.serve(ep, "connect")
        self.until(view["id"], "ready")
        self.fakes.wait(lambda: self.ctx.app.probe(self.ctx.app.serving(view["id"])["probe_id"])["status"] != "running", 30)
        info = self.model(exp)["lambda"]
        self.assertEqual((info["repo"], info["revision"], info["vllm_version"]), (REPO, ep["lambda"]["revision"], "0.34.0"))
        self.assertEqual((info["tool_call_parser"], info["parser_auto"], info["reasoning_parser"]),
                         ("hermes", True, None))
        self.assertEqual((info["dtype"], info["max_model_len"], info["max_model_len_reduced"], info["quantization"]),
                         ("bfloat16", 32768, False, None))
        self.assertEqual((info["state"], info["gpu"], info["price_cents_per_hour"]), ("ready", "A6000", 109))
        self.assertIsInstance(info["median_seconds"], float)
        # the experiment the other route returns carries it too (F26)
        _, added = self.call("POST", "/v1/experiments/%s/models" % exp, {"endpoint_id": ep["id"]})
        self.assertEqual(added["models"][0]["lambda"]["state"], "ready")

    def test_off_model_shows_the_gpu_and_price_of_its_newest_serving(self):
        ep, view = self.ready_serving()
        exp = self.experiment_with(ep)
        live = self.model(exp)["lambda"]  # live: from the live serving
        self.assertEqual((live["state"], live["gpu"], live["price_cents_per_hour"]), ("ready", "A6000", 109))
        self.ctx.app.update_serving(view["id"], status="ended")
        off = self.model(exp)["lambda"]  # off: from the newest row, which a relaunch uses
        self.assertEqual((off["state"], off["gpu"], off["price_cents_per_hour"], off["idle_ends_at"]), ("off", "A6000", 109, None))

    def test_lambda_state_names(self):
        ep, view = self.ready_serving()
        exp = self.experiment_with(ep)
        self.ctx.app.update_serving(view["id"], idle_since="2026-01-01T00:00:00.000000Z")
        self.assertEqual(self.model(exp)["lambda"]["state"], "idle")
        self.ctx.app.update_serving(view["id"], status="lost")
        self.assertEqual(self.model(exp)["lambda"]["state"], "lost")
        self.ctx.app.update_serving(view["id"], status="failed")
        self.assertEqual(self.model(exp)["lambda"]["state"], "failed")
        self.ctx.app.update_serving(view["id"], status="downloading")
        self.assertEqual(self.model(exp)["lambda"]["state"], "preparing")

    def test_api_endpoint_has_no_lambda_info(self):
        exp = self.call("POST", "/v1/experiments", {"name": "e"})[1]["id"]
        _, api = self.call("POST", "/v1/endpoints", {"label": "x", "call_method": "openai_compatible",
                                                     "base_url": "http://127.0.0.1:9/v1", "model": "m"})
        self.call("POST", "/v1/experiments/%s/models" % exp, {"endpoint_id": api["id"]})
        self.assertNotIn("lambda", self.model(exp))

    def test_delete_endpoint_with_live_serving_refused(self):
        ep, view = self.ready_serving()
        status, got = self.call("DELETE", "/v1/endpoints/" + ep["id"])
        self.assertEqual((status, got), (409, {"error": "serving_live"}))
        self.assertIsNotNone(self.ctx.app.endpoint(ep["id"]))
        self.call("DELETE", "/v1/lambda/servings/" + view["id"])
        self.assertEqual(self.call("DELETE", "/v1/endpoints/" + ep["id"])[0], 204)


class StoredShapeTest(RoutesBase):
    """The GPU table of a stored endpoint (F13) judges a split of the heads as the check does (R-P4-10)."""

    def table(self, query):
        status, got = self.call("GET", "/v1/lambda/types?" + query)
        self.assertEqual(status, 200, got)
        return {t["name"]: (t["fit"], t["why"]) for t in got["types"]}

    def test_stored_endpoint_splits_heads_like_the_check(self):
        check = self.check()
        self.mgr.checks[REPO] = dict(check, attention_heads=40, kv_heads=10)  # a Phi-3-medium shape
        ep = self.fakes.endpoint(tensor_heads=40, kv_heads=10)
        by_check = self.table("repo=%s&max_model_len=32768" % quote(REPO))
        by_row = self.table("endpoint_id=" + ep["id"])
        self.assertEqual(by_check["gpu_8x_a100"], ("no", "heads_split"))
        self.assertEqual(by_row["gpu_8x_a100"], ("no", "heads_split"))
        self.assertEqual(by_row, by_check)

    def test_stored_endpoint_without_kv_heads_cannot_judge_a_split(self):
        ep = self.fakes.endpoint(kv_heads=None)
        self.assertIsNone(ep["lambda"]["kv_heads"])
        table = self.table("endpoint_id=" + ep["id"])
        self.assertEqual(table["gpu_8x_a100"], ("no", "unknown_shape"))
        self.assertEqual(table["gpu_1x_a6000"], ("fits", None))
        self.assertEqual(table["gpu_1x_rtx6000"], ("no", "no_bf16"))

    def test_the_endpoint_route_stores_the_checks_kv_heads(self):
        check = self.check()
        ep = self.make_endpoint()
        self.assertEqual(ep["lambda"]["kv_heads"], check["kv_heads"])
        self.assertIsNotNone(check["kv_heads"])


class WiringTest(RoutesBase):
    def test_build_context_makes_the_manager(self):
        from klass_app.lambda_manager import LambdaManager
        from klass_app.server import build_context
        from tests.helpers import data_dir_with_seed, seed_path
        ctx = build_context(data_dir_with_seed(), seed_path(), workers=False)
        try:
            self.assertIsInstance(ctx.lambda_mgr, LambdaManager)
        finally:
            ctx.close()

    def test_close_does_not_terminate(self):
        ep, view = self.ready_serving()
        iid = self.ctx.app.serving(view["id"])["instance_id"]
        self.engine.stop()
        self.fakes.contexts.remove(self.ctx)  # closed here, not by the fakes
        self.ctx.close()
        self.assertIn(iid, self.fakes.instances())
        self.assertEqual([c for c in self.fakes.lambda_calls() if c["path"] == "/instance-operations/terminate"], [])

    def test_workers_start_the_monitor(self):
        from klass_app import runner
        started = []
        self.ctx.lambda_mgr.start = lambda: started.append(True)
        with mock.patch.object(self.ctx.sandbox, "start"), mock.patch.object(self.ctx.agentdojo, "start"):
            runner.start_workers(self.ctx)
        try:
            self.assertEqual(started, [True])
        finally:
            for worker in (self.ctx.batches, self.ctx.judges):
                worker.stop()
            self.ctx.batches = self.ctx.judges = None


if __name__ == "__main__":
    unittest.main()
