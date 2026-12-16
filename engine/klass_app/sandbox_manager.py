"""The engine's sandbox as one thing: Docker's state, the four images, and the executor process.

A monitor thread looks every 5 s (`tick`): Docker, through a 10 s cache (spec 5: `docker version` and `docker info` run
at most every 10 s); the images, at most every 30 s (their status takes up to nine docker calls); then the executor,
alive and answering. It starts the executor once Docker and the images are ready, restarts it once if it dies (a second
death leaves it `failed`), and tells the batch runner through callbacks when the sandbox becomes ready, when it is
lost, when a prepare ends, and when it will not become ready by itself (the executor ends `failed`, or Docker stops).
The routes read the snapshot the monitor keeps and never wait on the daemon, except for one detection before the
monitor's first pass.
"""
import os
import subprocess
import sys
import threading
import time
import traceback

from bench.sandbox import SandboxClient

from . import sandbox_docker, sandbox_images, seed
from .sandbox_exec import Executor, ExecutorError, exit_reason, owner_for

ENGINE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INTERVAL = 5.0
DETECT_TTL = 10.0  # Docker's state is asked again once the last answer is this old
IMAGE_TTL = 30.0
OFF_URL = "http://127.0.0.1:9"  # the discard port: nothing answers, so every execution call is "unavailable"
LOST_AFTER = 2  # failed checks in a row
UNANSWERED_AFTER = 2  # checks in a row an executor that runs, with Docker ready, gives no answer: then it is restarted
TERMINAL = ("done", "failed", "cancelled")


class DockerNotReady(Exception):
    """prepare() while Docker is not ready; the route answers 409 docker_not_ready."""


def _healthy(h):
    """The executor answers ok and sees all three of its images."""
    images = (h or {}).get("images")
    return bool(h and h.get("ok") and isinstance(images, dict) and images and all(images.values()))


def _created(docker, name):
    try:
        p = subprocess.run([docker, "image", "inspect", "--format", "{{.Created}}", name], capture_output=True,
                           text=True, timeout=30, env=sandbox_docker.docker_env())
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (p.stdout.strip() or None) if p.returncode == 0 else None


class SandboxManager:
    """See the module docstring. Uses ctx.data_dir only."""

    def __init__(self, ctx, interval=INTERVAL, image_ttl=IMAGE_TTL, health_timeout=15.0, detect_ttl=None):
        self.data_dir = ctx.data_dir
        self.engine_dir = ENGINE_DIR
        self.python = sys.executable  # the bundled Python in the packaged app
        self.interval, self.image_ttl, self.health_timeout = interval, image_ttl, health_timeout
        self.detect_ttl = DETECT_TTL if detect_ttl is None else detect_ttl
        self._detector = None  # sandbox_docker.Detector for the docker binary last found
        self.owner = owner_for(self.data_dir)
        self.source_hash = seed.sandbox_source_hash()
        self.tag = self.source_hash[:12]
        self._lock = threading.RLock()
        self._observe_lock = threading.Lock()  # one detection at a time
        self._halt = threading.Event()
        self._thread = None
        self._stopped = False
        self._docker = None   # the docker binary the last detection used
        self._det = None      # the last detect()
        self._img = None      # the last sandbox_images.status(), plus built_at
        self._img_at = 0.0
        self._prep = None     # the latest Prepare
        self._prep_ended = None  # the latest Prepare whose end has been handled
        self._exec = None     # the running Executor
        self._pending = None  # an Executor being started
        self._exec_state, self._exec_reason = "off", None
        self._deaths = 0      # since the allowance was last reset: one restart, then failed
        self._healthy = False
        self._armed = False   # on_lost may fire: the executor became ready since the last on_lost
        self._fails = 0
        self._unanswered = 0  # checks in a row the running executor gave no answer while Docker was ready
        self._client = None
        self._off = SandboxClient(OFF_URL, "")  # one object: the batch runner tells clients apart by identity
        self._callbacks = {"ready": [], "lost": [], "prepare_end": [], "failed": []}

    # --- callbacks ---------------------------------------------------------------------------------------------
    def on_ready(self, cb):
        """cb() each time the executor becomes healthy after not being healthy (the first start included)."""
        self._add("ready", cb)

    def on_lost(self, cb):
        """cb() once when Docker or the executor fails two checks in a row after being ready; again only after the
        next on_ready."""
        self._add("lost", cb)

    def on_prepare_end(self, cb):
        """cb(snapshot) once per prepare, when it ends done, failed or cancelled."""
        self._add("prepare_end", cb)

    def on_failed(self, cb):
        """cb(reason) when the sandbox will not become ready by itself: the executor ended `failed` (its second death
        or failed start since the allowance was last reset; nothing starts it again until Docker comes back or a
        prepare ends done), or the monitor saw Docker stop answering (reason "docker <state>", for example "docker
        stopped"). A batch held for the sandbox must not wait on either."""
        self._add("failed", cb)

    def _add(self, kind, cb):
        with self._lock:
            self._callbacks[kind].append(cb)

    def _fire(self, events):
        for kind, arg in events:
            with self._lock:
                if self._stopped:
                    return
                cbs = list(self._callbacks[kind])
            for cb in cbs:  # outside the lock: a callback may call back in
                try:
                    if kind in ("prepare_end", "failed"):
                        cb(arg)
                    else:
                        cb()
                except Exception:  # noqa: BLE001  logged, never fatal
                    traceback.print_exc(file=sys.stderr)

    # --- what the routes and the batch runner ask -------------------------------------------------------------------
    @property
    def names(self):
        """This install's four image names (sandbox_images.names_for), None before its CA exists."""
        return sandbox_images.names_for(self.data_dir, self.tag)

    @property
    def executor(self):
        with self._lock:
            return self._exec

    def status(self):
        """The GET /v1/sandbox payload."""
        det = self._known()
        with self._lock:
            img, prep, ended = self._img, self._prep, self._prep_ended
            ex = {"state": self._exec_state, "reason": self._exec_reason}
        snap = prep.snapshot() if prep is not None else None
        return {"docker": {k: det.get(k) for k in ("state", "version", "arch", "mem_bytes", "cpus")},
                "image": self._image(img, snap, prep is not None and prep is not ended),
                "executor": ex,
                "runs_at_once": sandbox_docker.max_sessions(det.get("mem_bytes")) - 1,
                "owner": self.owner}

    def _image(self, img, snap, unsettled):
        state = (img or {}).get("state") or "none"
        out = {"state": state, "step": None, "steps": len(sandbox_images.STEPS), "step_name": None, "reason": None,
               "size_bytes": None, "built_at": None}
        if snap is not None:
            out.update(step=snap["step"], steps=snap["steps"], step_name=snap["step_name"])
        if snap is not None and (snap["state"] == "building" or unsettled):  # unsettled: ended, images not yet re-read
            out["state"] = "building"
        elif state == "ready":
            out.update(size_bytes=img.get("size_bytes"), built_at=img.get("built_at"))
        elif snap is not None and snap["state"] == "cancelled":
            out.update(state="failed", reason="cancelled")
        else:
            fail = sandbox_images.last_failure(self.data_dir)
            if fail:
                out.update(state="failed", reason=fail.get("reason") or "other")
        return out

    def ready(self):
        """Docker ready, images ready, executor healthy."""
        with self._lock:
            return self._ready_locked()

    def _ready_locked(self):
        return (self._det is not None and self._det["state"] == "ready" and self._img is not None
                and self._img["state"] == "ready" and not self._building_locked() and self._exec is not None
                and self._healthy)

    def _building_locked(self):
        return self._prep is not None and (self._prep is not self._prep_ended
                                           or self._prep.snapshot()["state"] == "building")

    def client(self):
        """The running executor's SandboxClient (the same object while it runs); with none running, the one client
        that answers nothing (never absent())."""
        with self._lock:
            if self._exec is not None and self._client is not None:
                return self._client
        return self._off

    def record(self):
        """The spec.app.sandboxes entry while ready(), else None."""
        with self._lock:
            if not self._ready_locked():
                return None
            det, img = self._det, self._img
        return {"runtime": "runc", "docker_version": det.get("version"), "os": det.get("os"), "arch": det.get("arch"),
                "isolation": "per-run", "images": dict(img["images"]), "source_hash": self.source_hash}

    def prepare(self):
        """Start making the images unless that is under way; the payload. DockerNotReady unless Docker is ready."""
        det = self._known()
        if det["state"] != "ready":
            raise DockerNotReady("docker_not_ready")
        with self._lock:
            if not self._stopped and not self._building_locked():
                holder = []
                prep = sandbox_images.Prepare(self._docker, self.engine_dir, self.data_dir, self.tag,
                                              on_change=lambda snap: self._prep_changed(holder[0], snap))
                holder.append(prep)
                self._prep = prep
                prep.start()
        return self.status()

    def cancel_prepare(self):
        with self._lock:
            prep = self._prep
        if prep is not None and prep.snapshot()["state"] == "building":
            prep.cancel()
            try:
                prep.join(3.0)  # the cancel lands at once: answer with it
            except RuntimeError:  # called from the prepare's own thread (a callback)
                pass
        return self.status()

    def ensure_running(self):
        """Start the executor, in its own thread, when Docker and the images are ready. True when it is running or
        starting; False when it cannot start (Docker or the images not ready, or it failed twice)."""
        self._known()
        with self._lock:
            if self._exec is not None or self._pending is not None:
                return True
            start = self._begin_start_locked()
        if start is None:
            return False
        threading.Thread(target=self._start_and_fire, args=start, name="sandbox-executor-start", daemon=True).start()
        return True

    def _start_and_fire(self, ex, keep_log):
        events = []
        self._finish_start(ex, keep_log, events)
        self._fire(events)

    # --- the monitor ------------------------------------------------------------------------------------------------
    def start(self):
        """Run the monitor: a pass now, then every `interval` s. A no-op once running or stopped."""
        with self._lock:
            if self._thread is not None or self._stopped:
                return
            self._thread = threading.Thread(target=self._monitor, name="sandbox-monitor", daemon=True)
            self._thread.start()

    def _monitor(self):
        while not self._halt.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001  the monitor keeps looking
                traceback.print_exc(file=sys.stderr)
            self._halt.wait(self.interval)

    def stop(self):
        """Stop the monitor, any prepare and the executor. Callbacks no longer fire."""
        with self._lock:
            self._stopped = True
            self._halt.set()
            ex, pending, prep, thread = self._exec, self._pending, self._prep, self._thread
            self._exec = self._client = None
            self._healthy = False
            self._exec_state, self._exec_reason = "off", None
        if prep is not None:
            prep.cancel()
        for e in (pending, ex):
            if e is not None:
                e.stop()
        if thread is not None and thread is not threading.current_thread():
            thread.join(5.0)

    def tick(self):
        """One monitor pass (the monitor runs one every `interval` s)."""
        if self._halt.is_set():
            return
        events = []
        with self._lock:
            was = self._det
        det = self._observe()
        if was is not None and was["state"] == "ready" and det["state"] != "ready":
            events.append(("failed", "docker " + det["state"]))  # Docker went away: what waits for the sandbox stops
        self._check(det, events)
        self._fire(events)

    def _known(self):
        """The last detection; before the monitor's first pass, one made here."""
        with self._lock:
            det = self._det
        return det if det is not None else self._observe(first_only=True)

    def _observe(self, first_only=False):
        with self._observe_lock:
            with self._lock:
                if first_only and self._det is not None:
                    return self._det
            docker = sandbox_docker.find_docker(os.environ, packaged=False)
            if self._detector is None or self._detector.docker != docker:  # a new binary: its own cache
                self._detector = sandbox_docker.Detector(docker, ttl=self.detect_ttl)
            det = self._detector.get()
            with self._lock:
                was = self._det
                came_up = det["state"] == "ready" and was is not None and was["state"] != "ready"
                self._docker, self._det = docker, det
                if came_up:
                    self._reset_allowance_locked()
                due = came_up or self._img is None or time.monotonic() - self._img_at >= self.image_ttl
                refresh = det["state"] == "ready" and due and not self._building_locked()
            if refresh:
                self._refresh_images(docker)
            return det

    def _refresh_images(self, docker):
        st = sandbox_images.status(docker, self.tag, self.data_dir)
        st["built_at"] = _created(docker, st["names"]["sandbox"]) if st["state"] == "ready" else None
        with self._lock:
            self._img, self._img_at = st, time.monotonic()

    def _check(self, det, events):
        with self._lock:
            if self._stopped or self._pending is not None:
                return
            ex = self._exec
        alive = ex is not None and ex.alive()
        asked = alive and det["state"] == "ready"
        h = ex.health(timeout=self.health_timeout) if asked else None
        hung = False
        with self._lock:
            if self._stopped or self._pending is not None or self._exec is not ex:
                return
            self._unanswered = self._unanswered + 1 if asked and h is None else 0
            if asked and self._unanswered >= UNANSWERED_AFTER:
                hung, alive = True, False  # stopped below and restarted, on the same allowance as a death
            if ex is not None and not alive:
                self._exec = self._client = None
                self._unanswered = 0
                self._died_locked("the executor stopped answering" if hung else exit_reason(ex.returncode), events)
            self._note_health_locked(alive and _healthy(h), events)
            start = self._begin_start_locked()
        if ex is not None and not alive:
            ex.stop()  # closes its stdin pipe (it has exited, or it cleans up and exits; else it is killed)
        if start is not None:
            self._finish_start(start[0], start[1], events)

    def _note_health_locked(self, ok, events):
        if ok:
            self._fails = 0
            self._exec_state, self._exec_reason = "ready", None
            if not self._healthy:
                self._healthy = self._armed = True
                events.append(("ready", None))
            return
        self._healthy = False
        if self._exec is not None and self._exec_state == "ready":
            self._exec_state = "starting"  # running, not answering: Docker went away, or it is coming back
        if self._armed:
            self._fails += 1
            if self._fails >= LOST_AFTER:
                self._armed, self._fails = False, 0
                events.append(("lost", None))

    def _died_locked(self, reason, events):
        self._deaths += 1
        self._healthy = False
        self._exec_state = "failed" if self._deaths >= 2 else "off"
        self._exec_reason = reason
        if self._exec_state == "failed":
            events.append(("failed", reason))

    def _reset_allowance_locked(self):
        self._deaths = 0
        if self._exec_state == "failed":
            self._exec_state, self._exec_reason = "off", None

    def _begin_start_locked(self):
        """(executor, keep_log) to start now, or None; marks it pending so no one else starts one."""
        if (self._stopped or self._exec is not None or self._pending is not None or self._exec_state == "failed"
                or self._docker is None or self._det is None or self._det["state"] != "ready"
                or self._img is None or self._img["state"] != "ready" or self._building_locked()):
            return None
        ex = Executor(self.python, self.engine_dir, self.data_dir, self._docker, self.owner,
                      sandbox_docker.max_sessions(self._det.get("mem_bytes")), self._img["names"])  # the ones found ready
        self._pending = ex
        self._exec_state, self._exec_reason = "starting", None
        return ex, self._deaths > 0

    def _finish_start(self, ex, keep_log, events):
        err = h = None
        try:
            h = ex.start(keep_log=keep_log)
        except ExecutorError as e:
            err = str(e)
        except Exception as e:  # noqa: BLE001  never leave it pending
            err = "the executor could not be started: %s" % type(e).__name__
        with self._lock:
            self._pending = None
            keep = err is None and not self._stopped
            if keep:
                self._exec, self._client = ex, ex.client
                self._note_health_locked(_healthy(h), events)
            elif not self._stopped:
                self._died_locked(err, events)  # a start that fails counts as a death
        if not keep:
            ex.stop()

    # --- prepare ends -----------------------------------------------------------------------------------------------
    def _prep_changed(self, prep, snap):
        if snap["state"] not in TERMINAL:
            return
        try:
            self._prepare_finished(prep, snap)
        except Exception:  # noqa: BLE001  Prepare would swallow it silently
            traceback.print_exc(file=sys.stderr)

    def _prepare_finished(self, prep, snap):
        """In the Prepare's thread, once: re-read the images (however it ended), tell on_prepare_end, and after done
        start the executor."""
        with self._lock:
            if self._prep_ended is prep:
                return
            docker, stopped = self._docker, self._stopped
        done = snap["state"] == "done"
        try:
            if docker and not stopped:
                self._refresh_images(docker)
        finally:  # settled even if the re-read failed: the image state must not stay "building"
            with self._lock:
                self._prep_ended = prep
                if done:
                    self._reset_allowance_locked()
        self._fire([("prepare_end", dict(snap))])
        if done:
            with self._lock:
                start = self._begin_start_locked()
            if start is not None:
                events = []
                self._finish_start(start[0], start[1], events)
                self._fire(events)
