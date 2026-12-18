"""The Lambda manager keeping a serving alive and honest about cost (phase 4, Task 9): the monitor (tunnel, /health, the
Lambda status), the idle rule, the watchdog heartbeat, quit, sleep and wake, and reattaching when the app starts again.

Everything runs against tests/lambda_fakes.py: the fake Lambda API, the fake Hugging Face Hub and the fake ssh with the
fake vLLM behind its tunnels. The monitor ticks every 0.05 s, the Lambda status is read every 0.2 s, and the idle tests
move an injected clock instead of waiting real minutes. Most servings launch with purpose "batch" (probe-1 checks 1-3,
no probe row), so whether one is in use is only what the test's uses() says.
"""
import json
import os
import shlex
import tempfile
import threading
import time
import unittest

from klass_app import lambda_api, lambda_manager, lambda_ssh
from klass_app.lambda_manager import _iso, cost_cents
from tests import fake_lambda_api
from tests.lambda_fakes import DIGEST, LAMBDA_KEY, LambdaFakes

A6000 = {"instance_type": "gpu_1x_a6000", "region": "us-west-1"}
NOTICE_FIELDS = {"id", "kind", "serving_id", "instance_id", "instance_type", "gpu", "price_cents_per_hour",
                 "minutes_closed", "spent_closed_cents", "spent_total_cents", "hours_limit"}


class FakeClock:
    """The manager's wall clock: real time plus an offset, or frozen at one instant once freeze() is called."""

    def __init__(self):
        self.offset = 0.0
        self.frozen = None

    def __call__(self):
        return self.frozen if self.frozen is not None else time.time() + self.offset

    def freeze(self, at=None):
        self.frozen = time.time() if at is None else at
        return self.frozen

    def advance(self, seconds):
        if self.frozen is not None:
            self.frozen += seconds
        else:
            self.offset += seconds


def remote_args(call):
    return shlex.split(call["argv"][-1])[5:]


def target_ip(call):
    return next(a for a in call["argv"] if a.startswith("ubuntu@"))[len("ubuntu@"):]


class MonitorTestBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="klass-lambda-mon-")
        self.addCleanup(tmp.cleanup)
        self.patch(lambda_manager, "STATUS_EVERY", 0.2)
        self.fakes = LambdaFakes(os.path.realpath(tmp.name))
        self.addCleanup(self.fakes.close)
        self.clock = FakeClock()
        self.busy = set()  # endpoints a batch uses
        self.paused = set()  # endpoints whose batches are all paused
        self.use(self.fakes.ctx(clock=self.clock))

    def patch(self, obj, name, value):
        old = getattr(obj, name)
        setattr(obj, name, value)
        self.addCleanup(setattr, obj, name, old)

    def uses(self, endpoint_id):
        return {"batches": 1 if endpoint_id in self.busy else 0, "paused_only": endpoint_id in self.paused,
                "agentdojo": 0}

    def use(self, ctx):
        self.ctx, self.mgr = ctx, ctx.lambda_mgr
        self.events = []
        self.mgr.uses = self.uses
        self.mgr.on_ready(lambda eid: self.events.append(("ready", eid)))
        self.mgr.on_lost(lambda eid, code: self.events.append(("lost", eid, code)))
        self.mgr.on_failed(lambda eid, reason: self.events.append(("failed", eid, reason)))
        return ctx

    def restart(self, **kw):
        """The app quits (the manager stops; nothing is terminated) and opens again; the new manager is not started."""
        kw.setdefault("clock", self.clock)
        return self.use(self.fakes.restart(**kw))

    # --- reading -----------------------------------------------------------------------------------------------
    def serving(self, serving_id):
        return self.ctx.app.serving(serving_id)

    def until(self, serving_id, *statuses, timeout=20):
        def reached():
            row = self.serving(serving_id)
            return row if row["status"] in statuses else None
        return self.fakes.wait(reached, timeout)

    def launch_to(self, endpoint, status="ready", purpose="batch"):
        view = self.mgr.launch(endpoint["id"], purpose=purpose, **A6000)
        return self.until(view["id"], status)

    def wait_event(self, event, after=0, timeout=20):
        self.fakes.wait(lambda: event in self.events[after:], timeout)
        return self.events.index(event, after)

    def ticked(self, serving_id, at):
        """Wait until a tick has run at clock time `at` (every tick writes last_seen_at last), then one more."""
        self.fakes.wait(lambda: self.serving(serving_id)["last_seen_at"] == _iso(at))
        time.sleep(3 * self.mgr.interval)

    def terminates(self):
        return [c for c in self.fakes.lambda_calls() if c["path"] == "/instance-operations/terminate"]

    def heartbeats(self, ip=None, after=0):
        calls = self.fakes.step_calls("heartbeat")[after:]
        return [remote_args(c) for c in calls if ip is None or target_ip(c) == ip]

    def notices(self, kind=None):
        return [n for n in self.mgr.status()["notices"] if kind is None or n["kind"] == kind]

    def add_row(self, endpoint, **fields):
        """A serving row as an earlier run of the app left it (no launch): ready on an instance unless fields say."""
        now = self.clock()
        row = {"purpose": "batch", "instance_type": "gpu_1x_a6000", "description": "RTX A6000 (48 GB)",
               "gpu": "A6000", "gpus": 1, "region": "us-west-1", "price_cents_per_hour": 109, "status": "ready",
               "step": 7, "instance_id": "fake-instance-9999", "host_key": "ssh-ed25519 AAAA klassify-host",
               "ip": "203.0.113.99", "launched_at": _iso(now - 3600), "first_healthy": _iso(now - 3500),
               "last_seen_at": _iso(now - 60)}
        row.update(fields)
        return self.ctx.app.add_serving(endpoint["id"], **row)


class MonitorTest(MonitorTestBase):
    def test_tunnel_drop_pauses_then_reconnects(self):
        ep = self.fakes.endpoint()
        self.mgr.start()
        sv = self.launch_to(ep)
        self.fakes.edit_ssh(lambda st: st.update(drop_tunnels=True))
        lost = self.wait_event(("lost", ep["id"], "paused"), timeout=5)
        self.assertIsNone(self.mgr.current(ep["id"]))
        self.assertEqual(self.serving(sv["id"])["status"], "lost")
        self.fakes.edit_ssh(lambda st: st.update(drop_tunnels=False))
        self.wait_event(("ready", ep["id"]), after=lost)
        sid, url = self.mgr.current(ep["id"])
        self.assertEqual(sid, sv["id"])
        self.assertEqual(self.serving(sv["id"])["status"], "ready")
        self.assertEqual(len([c for c in self.fakes.lambda_calls() if c["path"] == "/instance-operations/launch"]), 1)
        self.assertEqual(self.fakes.step_calls("vllm_restart"), [])  # a dead tunnel is not a dead vLLM

    def test_health_failure_restarts_vllm_once(self):
        self.patch(lambda_manager, "HEALTH_LIMIT", 0.5)
        ep = self.fakes.endpoint()
        self.mgr.start()
        sv = self.launch_to(ep)
        self.fakes.set_vllm(health=False)
        lost = self.wait_event(("lost", ep["id"], "paused"), timeout=5)
        row = self.until(sv["id"], "failed")
        self.assertEqual((row["reason"], row["step"]), ("vllm_failed", 6))
        self.assertEqual(row["steps"][5]["status"], "fail")
        self.assertEqual(len(self.fakes.step_calls("vllm_restart")), 1)
        self.assertIn(("failed", ep["id"], "vllm_failed"), self.events)
        self.assertNotIn(("ready", ep["id"]), self.events[lost:])
        self.assertIn(row["instance_id"], self.fakes.instances())  # failed keeps it on: retry or terminate

    def test_reattach_refuses_a_changed_server(self):
        ep = self.fakes.endpoint()
        digest = "sha256:" + "0" * 64
        changes = (("version", lambda: self.fakes.set_vllm(version="0.36.0"),
                    lambda: self.fakes.set_vllm(version="0.34.0")),
                   ("max_model_len", lambda: self.fakes.set_vllm(max_model_len=16384),
                    lambda: self.fakes.set_vllm(max_model_len=32768)),
                   ("image_digest", lambda: self.fakes.set_step("vllm_info", out="image_digest=%s\nrunning=1\n" % digest),
                    lambda: self.fakes.clear_step("vllm_info")))
        for name, change, undo in changes:
            with self.subTest(changed=name):
                sv = self.launch_to(ep)
                self.restart()
                change()
                self.mgr.start()
                row = self.until(sv["id"], "failed")
                self.assertEqual(row["reason"], "server_changed")
                self.assertEqual(row["steps"][5]["detail"]["changed"], [name])
                self.assertNotIn(("ready", ep["id"]), self.events)
                self.assertIn(("failed", ep["id"], "server_changed"), self.events)
                self.assertIsNone(self.mgr.current(ep["id"]))
                self.assertIn(row["instance_id"], self.fakes.instances())
                undo()
                self.assertTrue(self.mgr.terminate(sv["id"], reason="user"))

    def test_reattach_refuses_a_changed_host_key(self):
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep)
        self.restart()
        self.fakes.edit_ssh(lambda st: st.update(host_key_mismatch=True))
        self.mgr.start()
        row = self.until(sv["id"], "failed")
        self.assertEqual((row["reason"], row["step"]), ("host_key_mismatch", 3))
        self.assertEqual(row["steps"][2]["status"], "fail")
        self.assertNotIn(("ready", ep["id"]), self.events)
        self.assertIn(("failed", ep["id"], "host_key_mismatch"), self.events)
        self.assertEqual(self.fakes.step_calls("vllm_restart"), [])

    def test_heartbeats_follow_use_and_the_interval(self):
        ep = self.fakes.endpoint()
        self.mgr.start()
        sv = self.launch_to(ep)
        ip = sv["ip"]
        self.fakes.wait(lambda: ["0", "12", "20"] in self.heartbeats(ip))  # step 4 said running; ready and unused: 0
        self.fakes.wait(lambda: self.serving(sv["id"])["heartbeat_running"] is False)
        mark = len(self.fakes.step_calls("heartbeat"))
        self.busy.add(ep["id"])  # in_use flips: a heartbeat at once, long before HEARTBEAT_EVERY
        self.fakes.wait(lambda: ["1", "12", "20"] in self.heartbeats(ip, after=mark), timeout=3)
        row = self.fakes.wait(lambda: (lambda r: r if r["heartbeat_running"] else None)(self.serving(sv["id"])))
        self.assertIsNotNone(row["last_heartbeat_at"])
        time.sleep(0.5)
        self.assertEqual(len(self.heartbeats(ip, after=mark)), 1)  # nothing changed: no more until HEARTBEAT_EVERY
        self.patch(lambda_manager, "HEARTBEAT_EVERY", 0.2)
        mark = len(self.fakes.step_calls("heartbeat"))
        self.fakes.wait(lambda: len(self.heartbeats(ip, after=mark)) >= 3, timeout=5)
        self.assertEqual({tuple(a) for a in self.heartbeats(ip, after=mark)}, {("1", "12", "20")})

    def test_lambda_says_the_instance_is_gone(self):
        ep = self.fakes.endpoint()
        self.mgr.start()
        sv = self.launch_to(ep)
        self.fakes.edit_lambda(lambda s: s["instances"][sv["instance_id"]].update(forced_status="preempted"))
        row = self.until(sv["id"], "ended", timeout=5)
        self.assertEqual(row["end_reason"], "gone")
        self.fakes.wait(lambda: ("lost", ep["id"], "gone") in self.events, timeout=5)  # fired just after the row is written
        self.assertIsNone(self.mgr.current(ep["id"]))
        self.assertFalse(self.mgr.view(row)["billable"])


class IdleTest(MonitorTestBase):
    def test_idle_terminates_after_the_setting(self):
        t0 = self.clock.freeze()
        self.ctx.app.set_lambda_settings({"idle_minutes": 10})
        ep = self.fakes.endpoint()
        self.mgr.start()
        sv = self.launch_to(ep)
        self.fakes.wait(lambda: self.serving(sv["id"])["idle_since"] == _iso(t0))
        self.assertEqual(self.mgr.view(self.serving(sv["id"]))["idle_ends_at"], _iso(t0 + 600))
        self.clock.advance(599)
        self.ticked(sv["id"], t0 + 599)
        self.assertEqual(self.serving(sv["id"])["status"], "ready")
        self.mgr.keep(sv["id"])  # 더 켜 두기: the wait starts again from now
        self.assertEqual(self.serving(sv["id"])["idle_since"], _iso(t0 + 599))
        self.clock.advance(599)
        self.ticked(sv["id"], t0 + 1198)
        self.assertEqual(self.serving(sv["id"])["status"], "ready")
        self.clock.advance(1)
        row = self.until(sv["id"], "ended", timeout=5)
        self.assertEqual(row["end_reason"], "idle")
        self.assertNotIn(sv["instance_id"], self.fakes.instances())
        self.assertNotIn(("lost", ep["id"], "gone"), self.events)  # no batch uses an idle serving: nothing to tell
        with self.assertRaises(LookupError):
            self.mgr.keep(sv["id"])

    def test_idle_off_keeps_it(self):
        t0 = self.clock.freeze()
        self.ctx.app.set_lambda_settings({"idle_minutes": None})
        ep = self.fakes.endpoint()
        self.mgr.start()
        sv = self.launch_to(ep)
        self.clock.advance(86400)
        self.ticked(sv["id"], t0 + 86400)
        row = self.serving(sv["id"])
        self.assertEqual(row["status"], "ready")
        self.assertIsNone(self.mgr.view(row)["idle_ends_at"])
        self.assertIn(sv["instance_id"], self.fakes.instances())

    def test_in_use_blocks_idle_and_marks_paused_only(self):
        t0 = self.clock.freeze()
        self.ctx.app.set_lambda_settings({"idle_minutes": 10})
        ep = self.fakes.endpoint()
        self.busy.add(ep["id"])
        self.paused.add(ep["id"])
        self.mgr.start()
        sv = self.launch_to(ep)
        self.clock.advance(86400)
        self.ticked(sv["id"], t0 + 86400)
        row = self.serving(sv["id"])
        self.assertEqual(row["status"], "ready")
        self.assertIsNone(row["idle_since"])
        self.assertTrue(self.mgr.in_use(ep["id"]))
        view = self.mgr.view(row)
        self.assertEqual((view["in_use"], view["kept_for_paused"], view["idle_ends_at"]), (True, True, None))
        billing = self.mgr.status()["billing"]
        self.assertTrue(billing["kept_for_paused"])
        self.assertEqual((billing["count"], billing["cents_per_hour"], billing["gpu"]), (1, 109, "A6000"))
        self.paused.clear()  # a batch runs: in use, but not kept only for a paused one
        self.assertFalse(self.mgr.status()["billing"]["kept_for_paused"])


    def lose_reach(self, held):
        """A ready serving (idle_minutes 10, frozen clock) that ssh can no longer reach (port 22 blocked) while
        Lambda still says active: it stays lost. held: a paused batch holds it."""
        t0 = self.clock.freeze()
        self.ctx.app.set_lambda_settings({"idle_minutes": 10})
        ep = self.fakes.endpoint()
        if held:
            self.busy.add(ep["id"])
            self.paused.add(ep["id"])
        self.mgr.start()
        sv = self.launch_to(ep)
        self.fakes.edit_ssh(lambda st: st.update(drop_tunnels=True, connect_fail=True))
        self.until(sv["id"], "lost", timeout=5)
        return t0, sv

    def test_a_lost_serving_that_nothing_uses_ends_idle(self):  # R-P4-9
        t0, sv = self.lose_reach(held=False)
        self.clock.advance(600)
        row = self.until(sv["id"], "ended", timeout=5)
        self.assertEqual(row["end_reason"], "idle")
        self.assertNotIn(sv["instance_id"], self.fakes.instances())

    def test_a_lost_serving_a_paused_batch_holds_is_kept(self):  # R-P4-9: in_use() still keeps it
        t0, sv = self.lose_reach(held=True)
        self.clock.advance(86400)
        self.ticked(sv["id"], t0 + 86400)
        row = self.serving(sv["id"])
        self.assertEqual((row["status"], row["idle_since"]), ("lost", None))
        self.assertIn(sv["instance_id"], self.fakes.instances())
        self.assertTrue(self.mgr.view(row)["kept_for_paused"])


class QuitTest(MonitorTestBase):
    def test_quit_plan_branches(self):
        self.assertEqual(self.mgr.quit_plan()["action"], "none")
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep)
        plan = self.mgr.quit_plan()
        self.assertEqual((plan["action"], plan["count"], plan["gpu"], plan["cents_per_hour"]), ("terminate", 1, "A6000", 109))
        self.assertEqual((plan["watchdog"], plan["watchdog_hours"]), (True, 12))
        self.assertGreaterEqual(plan["spent_cents"], 0)
        self.busy.add(ep["id"])
        plan = self.mgr.quit_plan()
        self.assertEqual((plan["action"], plan["gpu"], plan["cents_per_hour"], plan["count"]), ("ask", "A6000", 109, 1))
        self.ctx.app.set_lambda_settings({"quit_with_runs": "terminate"})
        self.assertEqual(self.mgr.quit_plan()["action"], "terminate")
        self.ctx.app.set_lambda_settings({"quit_with_runs": "keep", "watchdog": False})
        plan = self.mgr.quit_plan()
        self.assertEqual((plan["action"], plan["watchdog"]), ("ask", False))
        self.assertTrue(self.mgr.terminate(sv["id"], reason="user"))
        self.assertEqual(self.mgr.quit_plan()["action"], "none")

    def test_quit_plan_counts_a_launch_in_flight(self):
        # quit() ends a step-1 launch whose request is out; quit_plan() must see it too, or the app closes without
        # calling quit() and the instance that request makes bills with no watchdog
        self.fakes.edit_lambda(lambda s: s["delays"].update({"/instance-operations/launch": 2.0}))
        ep = self.fakes.endpoint()
        view = self.mgr.launch(ep["id"], purpose="batch", **A6000)
        self.fakes.wait(lambda: any(c["path"] == "/ssh-keys" and c["method"] == "POST" for c in self.fakes.lambda_calls()))
        time.sleep(0.3)  # the launch request is in flight
        self.assertIsNone(self.serving(view["id"])["instance_id"])
        plan = self.mgr.quit_plan()
        self.assertEqual((plan["action"], plan["count"], plan["gpu"], plan["cents_per_hour"]), ("terminate", 1, "A6000", 109))
        self.assertEqual(self.mgr.quit("terminate"), {"ok": True})
        row = self.serving(view["id"])
        self.assertEqual((row["status"], row["end_reason"]), ("ended", "quit"))
        self.assertIsNotNone(row["instance_id"])
        self.assertEqual(self.fakes.instances(), {})

    def test_quit_keep_terminates_idle_and_keeps_in_use(self):
        kept_ep, idle_ep = self.fakes.endpoint(), self.fakes.endpoint(dtype="float16")
        self.assertNotEqual(kept_ep["id"], idle_ep["id"])
        kept, idle = self.launch_to(kept_ep), self.launch_to(idle_ep)
        self.busy.add(kept_ep["id"])
        before = len(self.fakes.step_calls("heartbeat"))
        self.assertEqual(self.mgr.quit("keep"), {"ok": True})
        instances = self.fakes.instances()
        self.assertIn(kept["instance_id"], instances)
        self.assertNotIn(idle["instance_id"], instances)
        self.assertEqual((self.serving(idle["id"])["status"], self.serving(idle["id"])["end_reason"]), ("ended", "quit"))
        self.assertNotEqual(self.serving(kept["id"])["status"], "ended")
        self.assertIn(["1", "12", "20"], self.heartbeats(ip=kept["ip"], after=before))
        self.assertIn(("lost", idle_ep["id"], "gone"), self.events)
        with self.assertRaises(ValueError):
            self.mgr.quit("later")

    def test_failed_quit_terminate_is_retried_first_on_start(self):
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep)
        self.fakes.stop_lambda()
        started = time.monotonic()
        self.assertEqual(self.mgr.quit("terminate"), {"ok": False})
        self.assertLess(time.monotonic() - started, lambda_manager.QUIT_WAIT + 1)
        row = self.serving(sv["id"])
        self.assertTrue(row["terminate_pending"])
        self.assertEqual((row["status"], row["end_reason"]), ("terminating", "quit"))
        self.assertTrue(self.mgr.view(row)["billable"])

        self.fakes.start_lambda()
        seen = len(self.fakes.lambda_calls())
        self.restart()
        self.mgr.start()
        row = self.until(sv["id"], "ended")
        self.assertEqual((row["end_reason"], row["terminate_pending"]), ("quit", False))
        calls = self.fakes.lambda_calls()[seen:]
        self.assertEqual((calls[0]["method"], calls[0]["path"]), ("POST", "/instance-operations/terminate"))
        self.assertEqual(calls[0]["body"]["instance_ids"], [sv["instance_id"]])
        notice = self.fakes.wait(lambda: self.notices("terminated_pending"))[0]
        self.assertEqual(set(notice), NOTICE_FIELDS)
        self.assertEqual((notice["serving_id"], notice["instance_id"], notice["gpu"], notice["price_cents_per_hour"]),
                         (sv["id"], sv["instance_id"], "A6000", 109))
        self.assertEqual(self.fakes.instances(), {})
        self.mgr.dismiss(notice["id"])
        self.assertEqual(self.notices(), [])
        with self.assertRaises(LookupError):
            self.mgr.dismiss(notice["id"])


class PowerTest(MonitorTestBase):
    def test_suspend_pauses_and_resume_continues(self):
        kept_ep, idle_ep = self.fakes.endpoint(), self.fakes.endpoint(dtype="float16")
        kept, idle = self.launch_to(kept_ep), self.launch_to(idle_ep)
        self.busy.add(kept_ep["id"])
        self.mgr.start()
        mark = len(self.events)
        self.assertEqual(self.mgr.power("suspend"), {"ok": True})
        self.assertIn(("lost", kept_ep["id"], "paused"), self.events[mark:])
        self.assertIsNone(self.mgr.current(kept_ep["id"]))
        self.assertEqual(self.serving(kept["id"])["status"], "lost")
        self.assertNotIn(idle["instance_id"], self.fakes.instances())
        self.assertEqual(self.serving(idle["id"])["status"], "ended")
        time.sleep(0.5)  # asleep: nothing reconnects until the wake
        self.assertNotIn(("ready", kept_ep["id"]), self.events[mark:])
        self.assertEqual(self.serving(kept["id"])["status"], "lost")
        mark = len(self.events)
        self.mgr.power("resume")
        self.wait_event(("ready", kept_ep["id"]), after=mark)
        self.assertEqual(self.mgr.current(kept_ep["id"])[0], kept["id"])
        self.assertIn(kept["instance_id"], self.fakes.instances())

        with self.subTest("a terminate that failed at sleep is sent at the wake (F11)"):
            idle = self.launch_to(idle_ep)
            self.fakes.stop_lambda()
            self.mgr.power("suspend")
            row = self.serving(idle["id"])
            self.assertEqual((row["status"], row["terminate_pending"]), ("terminating", True))
            self.fakes.start_lambda()
            mark = len(self.events)
            self.mgr.power("resume")
            row = self.until(idle["id"], "ended")
            self.assertFalse(row["terminate_pending"])
            self.assertNotIn(idle["instance_id"], self.fakes.instances())
            self.wait_event(("ready", kept_ep["id"]), after=mark)

        with self.assertRaises(ValueError):
            self.mgr.power("hibernate")


class WorkingHeartbeatTest(MonitorTestBase):
    """I6: with the watchdog on, the instance hears "1" whenever the manager works on a serving or keeps it through a
    sleep, so its own idle rule or hour limit never ends it mid-retry, mid-download or asleep."""

    def fail_at_vllm(self, ep):
        self.fakes.set_step("vllm_start", code=1, err="docker: boom\n")
        view = self.mgr.launch(ep["id"], purpose="batch", **A6000)
        return self.until(view["id"], "failed")

    def test_a_retry_from_failed_says_running(self):
        ep = self.fakes.endpoint()
        self.mgr.start()
        sv = self.fail_at_vllm(ep)
        ip = sv["ip"]
        self.fakes.wait(lambda: ["0", "12", "20"] in self.heartbeats(ip))  # failed and unused: the watchdog may end it
        self.fakes.wait(lambda: self.serving(sv["id"])["heartbeat_running"] is False)
        mark = len(self.fakes.step_calls("heartbeat"))
        self.fakes.clear_step("vllm_start")
        self.mgr.retry(sv["id"])
        self.fakes.wait(lambda: ["1", "12", "20"] in self.heartbeats(ip, after=mark), timeout=5)
        self.until(sv["id"], "ready")

    def test_a_long_download_says_running_every_heartbeat_interval(self):
        self.patch(lambda_manager, "HEARTBEAT_EVERY", 0.2)
        self.fakes.set_step("download", seconds=2.0)
        ep = self.fakes.endpoint()
        view = self.mgr.launch(ep["id"], purpose="batch", **A6000)
        self.fakes.wait(lambda: self.serving(view["id"])["status"] == "downloading")
        sv = self.until(view["id"], "ready")
        beats = self.heartbeats(sv["ip"])
        self.assertGreaterEqual(len(beats), 4, beats)  # step 4's, then the download's every 0.2 s
        self.assertEqual({tuple(b) for b in beats}, {("1", "12", "20")})

    def test_a_long_wait_for_vllm_says_running_every_heartbeat_interval(self):
        self.patch(lambda_manager, "HEARTBEAT_EVERY", 0.2)
        self.fakes.set_vllm(health=False)
        ep = self.fakes.endpoint()
        view = self.mgr.launch(ep["id"], purpose="batch", **A6000)
        self.fakes.wait(lambda: self.serving(view["id"])["status"] == "starting")
        ip = self.serving(view["id"])["ip"]
        self.fakes.wait(lambda: len(self.heartbeats(ip)) >= 4, timeout=10)
        self.fakes.set_vllm(health=True)
        self.until(view["id"], "ready")
        self.assertEqual({tuple(b) for b in self.heartbeats(ip)}, {("1", "12", "20")})

    def test_suspend_says_running_for_what_it_keeps(self):
        kept_ep, idle_ep = self.fakes.endpoint(), self.fakes.endpoint(dtype="float16")
        kept, idle = self.launch_to(kept_ep), self.launch_to(idle_ep)
        self.busy.add(kept_ep["id"])
        mark = len(self.fakes.step_calls("heartbeat"))
        self.assertEqual(self.mgr.power("suspend"), {"ok": True})
        self.assertEqual(self.heartbeats(kept["ip"], after=mark), [["1", "12", "20"]])
        self.assertEqual(self.heartbeats(idle["ip"], after=mark), [])  # terminated, not kept
        self.assertEqual(self.serving(idle["id"])["status"], "ended")
        self.assertTrue(self.serving(kept["id"])["heartbeat_running"])

    def test_a_retried_serving_is_not_ended_idle_on_its_first_ready_tick(self):  # M1
        t0 = self.clock.freeze()
        self.ctx.app.set_lambda_settings({"idle_minutes": 10})
        ep = self.fakes.endpoint()
        self.mgr.start()
        sv = self.fail_at_vllm(ep)
        self.fakes.wait(lambda: self.serving(sv["id"])["idle_since"] == _iso(t0))
        self.clock.advance(590)  # failed and unused for almost the idle minutes
        self.ticked(sv["id"], t0 + 590)
        self.assertEqual(self.serving(sv["id"])["status"], "failed")
        self.fakes.clear_step("vllm_start")
        self.mgr.retry(sv["id"])
        self.until(sv["id"], "ready")
        self.clock.advance(20)  # past the old idle start's limit, but just after the serving became ready again
        self.fakes.wait(lambda: (lambda r: r["status"] == "ended" or r["last_seen_at"] == _iso(t0 + 610))(
            self.serving(sv["id"])))
        time.sleep(3 * self.mgr.interval)
        row = self.serving(sv["id"])
        self.assertEqual((row["status"], row["end_reason"]), ("ready", None))
        # a fresh idle start, not the old t0: a tick between ready and the advance stamps t0+590, one after it t0+610
        self.assertIsNotNone(row["idle_since"])
        self.assertTrue(_iso(t0 + 590) <= row["idle_since"] <= _iso(t0 + 610), (row["idle_since"], _iso(t0)))
        self.assertIn(sv["instance_id"], self.fakes.instances())


class CrashLoopTest(MonitorTestBase):
    """L2 (R-P4-22): while /health does not answer, the vLLM container is looked at every CRASH_EVERY seconds. One that
    has restarted CRASH_RESTARTS times, or is neither running nor restarting, fails step 6 at once with its restarts, its
    state and its log's tail, instead of at HEALTH_LIMIT (20 paid minutes); a slow start that stays up still passes.
    The clock moves 5 s a manager poll, so a fake minute passes in a few real seconds."""
    TRACEBACK = ("Traceback (most recent call last):\n"
                 "RuntimeError: CUDA driver version is insufficient for CUDA runtime version\n")

    def container(self, restarts, state):
        self.fakes.set_step("vllm_info", out="image_digest=%s\nrunning=%d\nrestarts=%d\nstate=%s\n"
                                              % (DIGEST, 1 if state == "running" else 0, restarts, state))

    def run_clock(self, done, limit):
        """Move the clock 5 s at a time until done(); the fake seconds it took (the test fails past limit)."""
        moved = 0
        while not done():
            self.assertLess(moved, limit, "still waiting after %d fake seconds" % moved)
            self.clock.advance(5)
            moved += 5
            time.sleep(0.06)
        return moved

    def starting(self, ep):
        view = self.mgr.launch(ep["id"], purpose="batch", **A6000)
        self.fakes.wait(lambda: self.serving(view["id"])["status"] == "starting" and self.fakes.step_calls("vllm_start"))
        return view["id"]

    def assert_failed_with(self, sid, restarts, state):
        row = self.serving(sid)
        self.assertEqual((row["status"], row["reason"], row["step"]), ("failed", "vllm_failed", 6))
        detail = row["steps"][5]["detail"]
        self.assertEqual((detail["restarts"], detail["state"]), (restarts, state))
        self.assertIn("CUDA driver version is insufficient", detail["log_tail"])
        self.assertIn(row["instance_id"], self.fakes.instances())  # failed keeps it on: retry or terminate

    def test_a_crash_looping_container_fails_the_step_within_a_minute(self):
        self.fakes.set_vllm(health=False)
        self.fakes.set_step("vllm_log", out=self.TRACEBACK)
        self.container(3, "restarting")
        ep = self.fakes.endpoint()
        sid = self.starting(ep)
        moved = self.run_clock(lambda: self.serving(sid)["status"] != "starting", lambda_manager.HEALTH_LIMIT)
        self.assertLessEqual(moved, 60)
        self.assert_failed_with(sid, 3, "restarting")
        self.wait_event(("failed", ep["id"], "vllm_failed"))

    def test_a_stopped_container_fails_the_step(self):
        self.fakes.set_vllm(health=False)
        self.fakes.set_step("vllm_log", out=self.TRACEBACK)
        self.container(0, "exited")
        sid = self.starting(self.fakes.endpoint())
        moved = self.run_clock(lambda: self.serving(sid)["status"] != "starting", lambda_manager.HEALTH_LIMIT)
        self.assertLessEqual(moved, 60)
        self.assert_failed_with(sid, 0, "exited")

    def test_a_slow_start_that_stays_up_passes(self):
        self.fakes.set_vllm(health=False)
        self.container(2, "restarting")  # below CRASH_RESTARTS: it may still come up
        sid = self.starting(self.fakes.endpoint())
        self.run_clock(lambda: len(self.fakes.step_calls("vllm_info")) >= 3, 300)
        self.container(2, "running")
        self.run_clock(lambda: len(self.fakes.step_calls("vllm_info")) >= 5, 300)
        self.assertEqual(self.serving(sid)["status"], "starting")
        self.fakes.set_vllm(health=True)
        self.until(sid, "ready")

    def test_a_crash_loop_after_the_reconnects_restart_fails_it(self):
        ep = self.fakes.endpoint()
        self.busy.add(ep["id"])  # in use: the idle rule leaves it while the clock moves
        self.mgr.start()
        sv = self.launch_to(ep)
        self.fakes.set_step("vllm_log", out=self.TRACEBACK)
        self.container(3, "restarting")
        self.fakes.set_vllm(health=False)
        self.wait_event(("lost", ep["id"], "paused"))
        self.fakes.wait(lambda: self.fakes.step_calls("vllm_restart"))
        moved = self.run_clock(lambda: self.serving(sv["id"])["status"] != "lost", lambda_manager.HEALTH_LIMIT)
        self.assertLessEqual(moved, 90)
        self.assert_failed_with(sv["id"], 3, "restarting")
        self.assertEqual(len(self.fakes.step_calls("vllm_restart")), 1)
        self.wait_event(("failed", ep["id"], "vllm_failed"))


class StartTest(MonitorTestBase):
    def test_start_with_a_gone_instance(self):
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep)
        self.restart()
        self.fakes.edit_lambda(lambda s: s["instances"][sv["instance_id"]].update(forced_status="terminated"))
        self.mgr.start()
        row = self.until(sv["id"], "ended")
        self.assertEqual(row["end_reason"], "gone")
        self.wait_event(("lost", ep["id"], "gone"))
        self.assertFalse(os.path.exists(os.path.join(self.fakes.data_dir, "lambda", "known_hosts", sv["id"])))
        self.assertIsNone(self.mgr.status()["billing"])

    def test_restart_mid_launch_resumes_from_its_step(self):
        self.fakes.set_step("download", seconds=2.0)
        ep = self.fakes.endpoint()
        view = self.mgr.launch(ep["id"], purpose="batch", **A6000)
        self.until(view["id"], "downloading")
        self.fakes.wait(lambda: self.fakes.step_calls("download"))  # the download runs on the instance
        self.restart()
        self.assertEqual(self.serving(view["id"])["status"], "downloading")
        self.fakes.clear_step("download")
        self.mgr.start()
        row = self.until(view["id"], "ready")
        self.assertEqual([s["status"] for s in row["steps"]], ["done"] * 7)
        self.assertEqual(self.mgr.current(ep["id"])[0], view["id"])
        self.assertEqual(len([c for c in self.fakes.lambda_calls() if c["path"] == "/instance-operations/launch"]), 1)
        for step, count in (("gpu", 1), ("pull", 1), ("download", 2), ("vllm_start", 1)):
            self.assertEqual(len(self.fakes.step_calls(step)), count, step)
        self.assertIn(("ready", ep["id"]), self.events)

    def test_watchdog_notice(self):
        ep = self.fakes.endpoint()
        now = self.clock.freeze()
        sv = self.add_row(ep, watchdog=True, last_heartbeat_at=_iso(now - 13 * 3600), heartbeat_running=True,
                          last_seen_at=_iso(now - 13 * 3600))
        quiet = self.add_row(self.fakes.endpoint(dtype="float16"), instance_id="fake-instance-9998", watchdog=True,
                             last_heartbeat_at=_iso(now - 13 * 3600), heartbeat_running=False,
                             last_seen_at=_iso(now - 13 * 3600))
        self.restart()
        self.mgr.start()
        self.assertEqual(self.until(sv["id"], "ended")["end_reason"], "gone")
        self.until(quiet["id"], "ended")
        self.wait_event(("lost", ep["id"], "gone"))
        notice = self.fakes.wait(lambda: self.notices("watchdog_ended"))
        self.assertEqual(len(notice), 1)  # the other one's last heartbeat said nothing ran: not the 12 h limit
        notice = notice[0]
        self.assertEqual(set(notice), NOTICE_FIELDS)
        self.assertEqual((notice["serving_id"], notice["instance_id"], notice["hours_limit"], notice["gpu"]),
                         (sv["id"], "fake-instance-9999", 12, "A6000"))
        self.assertEqual([n["serving_id"] for n in self.notices("kept_while_closed")], [quiet["id"]])

    def test_kept_while_closed_notice(self):
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep)
        now = time.time()
        self.restart(clock=FakeClock())
        self.mgr.clock.freeze(now)
        self.ctx.app.update_serving(sv["id"], last_seen_at=_iso(now - 552 * 60), first_healthy=_iso(now - 600 * 60))
        self.mgr.start()
        notice = self.fakes.wait(lambda: self.notices("kept_while_closed"))[0]
        self.assertEqual(set(notice), NOTICE_FIELDS)
        self.assertEqual((notice["serving_id"], notice["instance_id"], notice["gpu"], notice["price_cents_per_hour"]),
                         (sv["id"], sv["instance_id"], "A6000", 109))
        self.assertEqual(notice["minutes_closed"], 552)
        self.assertEqual(round(notice["spent_closed_cents"]), 1003)
        self.assertEqual(notice["spent_total_cents"], cost_cents(109, _iso(now - 600 * 60), _iso(now)))
        self.wait_event(("ready", ep["id"]))  # the same instance, attached again
        self.assertEqual(self.mgr.current(ep["id"])[0], sv["id"])
        self.fakes.wait(lambda: self.serving(sv["id"])["idle_since"] == _iso(now))  # the idle rule runs from the reattach

    def test_orphan_by_tag_only(self):
        install = lambda_ssh.install_id(self.fakes.data_dir)
        kind = fake_lambda_api.FIXTURE_TYPES["gpu_1x_a6000"]["instance_type"]

        def add(state):
            for iid, tags in (("fake-orphan-0001", [{"key": "klassify-install", "value": install},
                                                    {"key": "klassify-serving", "value": "sv_00000000"}]),
                              ("fake-other-0001", [{"key": "owner", "value": "someone"}])):
                state["instances"][iid] = {"id": iid, "name": iid, "region": {"name": "us-west-1"},
                                           "instance_type": dict(kind), "tags": tags, "ip": "203.0.113.200",
                                           "launched_at": time.time()}
        self.fakes.edit_lambda(add)
        self.mgr.start()
        orphans = self.fakes.wait(lambda: self.notices("orphan"))
        time.sleep(0.3)
        orphans = self.notices("orphan")
        self.assertEqual([n["instance_id"] for n in orphans], ["fake-orphan-0001"])
        self.assertEqual(set(orphans[0]), NOTICE_FIELDS)
        self.assertEqual((orphans[0]["instance_type"], orphans[0]["gpu"], orphans[0]["price_cents_per_hour"]),
                         ("gpu_1x_a6000", "A6000", 109))
        self.assertEqual(self.terminates(), [])
        self.assertEqual(set(self.fakes.instances()), {"fake-orphan-0001", "fake-other-0001"})

    def test_unknown_without_key(self):
        ep = self.fakes.endpoint()
        sv = self.add_row(ep)
        self.restart()
        self.ctx.secrets.set("lambda", None)
        seen = len(self.fakes.lambda_calls())
        self.mgr.start()
        self.until(sv["id"], "unknown")
        time.sleep(0.5)
        status = self.mgr.status()
        self.assertEqual((status["lambda"], status["key"]), ("no_key", False))
        self.assertTrue(status["billing"]["unknown"])
        self.assertEqual([v["state"] for v in status["servings"]], ["unknown"])
        self.assertEqual(len(self.fakes.lambda_calls()), seen)

    def test_stop_never_terminates(self):
        ep = self.fakes.endpoint()
        self.mgr.start()
        sv = self.launch_to(ep)
        self.mgr.stop()
        self.assertIn(sv["instance_id"], self.fakes.instances())
        self.assertEqual(self.serving(sv["id"])["status"], "ready")
        self.assertEqual(self.terminates(), [])
        self.assertFalse(any(t.name == "lambda-monitor" and t.is_alive() for t in threading.enumerate()))


class StatusTest(MonitorTestBase):
    def test_status_payload(self):
        ep = self.fakes.endpoint()
        self.assertIsNone(self.mgr.status()["billing"])
        sv = self.launch_to(ep)
        status = self.mgr.status()
        self.assertEqual(set(status), {"key", "hf_token", "lambda", "api", "ssh", "ssh_fingerprint", "settings",
                                       "servings", "billing", "notices"})
        self.assertEqual((status["key"], status["hf_token"], status["lambda"]), (True, True, "ok"))
        self.assertEqual((status["api"], status["ssh"]), (self.fakes.lambda_base, self.fakes.ssh))
        self.assertRegex(status["ssh_fingerprint"], r"^SHA256:")
        self.assertEqual(status["settings"], self.ctx.app.lambda_settings())
        self.assertEqual([v["id"] for v in status["servings"]], [sv["id"]])
        self.assertEqual(set(status["billing"]), {"count", "cents_per_hour", "spent_cents", "gpu", "idle_ends_at",
                                                  "kept_for_paused", "unknown"})
        self.assertEqual((status["billing"]["count"], status["billing"]["unknown"]), (1, False))
        text = json.dumps(status)
        for bad in ("203.0.113.", LAMBDA_KEY, "jupyter", "ssh-ed25519"):
            self.assertNotIn(bad, text)
        seen = len(self.fakes.lambda_calls()), len(self.fakes.ssh_calls())
        for _ in range(5):
            self.mgr.status()
        self.assertEqual((len(self.fakes.lambda_calls()), len(self.fakes.ssh_calls())), seen)  # F28: no network

    def test_settings_change_sends_a_heartbeat_and_toggles_the_watchdog(self):
        ep = self.fakes.endpoint()
        self.mgr.start()
        sv = self.launch_to(ep)
        before = len(self.fakes.step_calls("heartbeat"))
        settings = self.mgr.set_settings({"watchdog_hours": 24})
        self.assertEqual(settings["watchdog_hours"], 24)
        self.fakes.wait(lambda: any(args[1] == "24" for args in self.heartbeats(after=before)))
        self.mgr.set_settings({"watchdog": False})
        self.fakes.wait(lambda: self.fakes.step_calls("watchdog_remove"))
        self.fakes.wait(lambda: self.serving(sv["id"])["watchdog"] is False)
        installs = len(self.fakes.step_calls("watchdog_install"))
        self.mgr.set_settings({"watchdog": True})
        self.fakes.wait(lambda: len(self.fakes.step_calls("watchdog_install")) > installs)
        self.fakes.wait(lambda: self.serving(sv["id"])["watchdog"] is True)
        with self.assertRaises(ValueError):
            self.mgr.set_settings({"watchdog_hours": 7})


class TerminateTest(MonitorTestBase):
    def test_terminate_waits_a_bounded_time_for_the_launch_request(self):
        self.fakes.edit_lambda(lambda s: s["delays"].update({"/instance-operations/launch": 2.0}))
        ep = self.fakes.endpoint()
        view = self.mgr.launch(ep["id"], purpose="batch", **A6000)
        # step 1 registers the app's key, makes a host key and sends the launch request: it is in flight a moment later
        self.fakes.wait(lambda: any(c["path"] == "/ssh-keys" and c["method"] == "POST" for c in self.fakes.lambda_calls()))
        time.sleep(0.3)
        started = time.monotonic()
        self.assertFalse(self.mgr.terminate(view["id"], reason="stopped", wait=0.2))
        self.assertLess(time.monotonic() - started, 1.0)
        row = self.serving(view["id"])
        self.assertEqual((row["status"], row["terminate_pending"], row["end_reason"]), ("terminating", True, "stopped"))
        row = self.until(view["id"], "ended")  # the instance it made is terminated once the request returns
        self.assertEqual((row["end_reason"], row["terminate_pending"]), ("stopped", False))
        self.assertIsNotNone(row["instance_id"])
        self.assertEqual([c["body"]["instance_ids"] for c in self.terminates()], [[row["instance_id"]]])
        self.assertEqual(self.fakes.instances(), {})
        self.assertEqual(self.fakes.step_calls("gpu"), [])

    def test_two_terminates_at_once_send_one(self):
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep)
        self.fakes.edit_lambda(lambda s: s["delays"].update({"/instance-operations/terminate": 0.5}))
        results = []
        threads = [threading.Thread(target=lambda r: results.append(self.mgr.terminate(sv["id"], reason=r)), args=(r,))
                   for r in ("user", "stopped")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(results, [True, True])  # the second waited for the first's answer
        self.assertEqual(len(self.terminates()), 1)
        self.assertEqual(self.serving(sv["id"])["status"], "ended")
        self.assertEqual(self.events.count(("lost", ep["id"], "gone")), 1)

    def test_a_failed_terminate_is_pending_and_can_be_sent_again(self):
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep)
        self.fakes.stop_lambda()
        self.assertFalse(self.mgr.terminate(sv["id"], reason="user"))
        row = self.serving(sv["id"])
        self.assertEqual((row["status"], row["terminate_pending"]), ("terminating", True))
        self.assertIsNone(self.mgr.current(ep["id"]))
        self.assertEqual(self.mgr.status()["lambda"], "unreachable")
        self.fakes.start_lambda()
        self.assertTrue(self.mgr.terminate(sv["id"], reason="user"))
        row = self.serving(sv["id"])
        self.assertEqual((row["status"], row["end_reason"], row["terminate_pending"]), ("ended", "user", False))
        self.assertEqual(self.fakes.instances(), {})
        self.assertIn(("lost", ep["id"], "gone"), self.events)  # F6: a batch on it must not relaunch by itself


    def test_a_blocked_answer_is_its_own_lambda_state(self):  # M10: never "ok" in the pill's unknown-state line
        ep = self.fakes.endpoint()
        sv = self.launch_to(ep)
        self.patch(lambda_api, "USER_AGENT", "Python-urllib/3.9")  # the agent Cloudflare answers with a bare 403
        self.assertFalse(self.mgr.terminate(sv["id"], reason="user"))
        self.assertEqual(self.mgr.status()["lambda"], "blocked")
        self.assertEqual(self.serving(sv["id"])["terminate_pending"], True)
        lambda_api.USER_AGENT = "Klassify (desktop)"
        self.assertTrue(self.mgr.terminate(sv["id"], reason="user"))
        self.assertEqual(self.mgr.status()["lambda"], "ok")

if __name__ == "__main__":
    unittest.main()
