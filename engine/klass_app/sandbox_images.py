"""Build the four sandbox images on the user's machine, with a CA made once per install."""
import json
import os
import re
import shutil
import subprocess
import threading
import time

from klass_app.sandbox_docker import docker_env

STEPS = ("fakenet", "ca", "base", "ca_layer", "office")
_LABEL = "klassify.sandbox=1"
_TAIL_BYTES = 8192
_NETWORK = ("Temporary failure resolving", "Could not resolve", "i/o timeout", "TLS handshake timeout",
            "connection refused", "Failed to fetch")


def image_names(tag):
    return {"fakenet": "klassify-fakenet:" + tag, "base": "klassify-sandbox-base:" + tag,
            "sandbox": "klassify-sandbox:" + tag, "office": "klassify-sandbox-office:" + tag}


def _run(docker, args, timeout=30):
    try:
        p = subprocess.run([docker] + args, capture_output=True, text=True, timeout=timeout, env=docker_env())
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def _labelled(docker):
    out = _run(docker, ["image", "ls", "--filter", "label=" + _LABEL, "--format", "{{.Repository}}:{{.Tag}}"])
    return [l.strip() for l in (out or "").splitlines() if l.strip()]


def status(docker, tag):
    """ready: all four tagged images exist. stale: not ready, but some klassify.sandbox=1 image does."""
    names = image_names(tag)
    images = {}
    if docker:
        for name in names.values():
            iid = _run(docker, ["image", "inspect", "--format", "{{.Id}}", name])
            if iid:
                images[name] = iid
    if len(images) == len(names):
        total = 0
        for name in names.values():
            size = _run(docker, ["image", "inspect", "--format", "{{.Size}}", name])
            try:
                total += int(size)
            except (TypeError, ValueError):
                return {"state": "ready", "images": images, "size_bytes": None}
        return {"state": "ready", "images": images, "size_bytes": total}
    if docker and _labelled(docker):
        return {"state": "stale", "images": images, "size_bytes": None}
    return {"state": "none", "images": images, "size_bytes": None}


def _state_path(data_dir):
    return os.path.join(data_dir, "sandbox", "state.json")


def last_failure(data_dir):
    """{"failed_at", "reason", "detail"} of the last failed prepare, or None."""
    try:
        with open(_state_path(data_dir), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_atomic(path, text, mode=0o644):
    tmp = "%s.%d.tmp" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def classify(text):
    if "no space left on device" in text:
        return "disk"
    if "Cannot connect to the Docker daemon" in text:
        return "docker"
    if any(m in text for m in _NETWORK):
        return "network"
    return "other"


class _Failed(Exception):
    def __init__(self, reason, detail):
        Exception.__init__(self, reason)
        self.reason, self.detail = reason, detail


class _Cancelled(Exception):
    pass


class Prepare:
    def __init__(self, docker, engine_dir, data_dir, tag, on_change=None):
        self.docker, self.engine_dir, self.data_dir, self.tag = docker, engine_dir, data_dir, tag
        self.on_change = on_change
        self.names = image_names(tag)
        self._lock = threading.Lock()
        self._snap = self._fresh()
        self._thread = None
        self._proc = None
        self._cancel = False

    @staticmethod
    def _fresh():
        return {"state": "building", "step": 0, "steps": len(STEPS), "step_name": STEPS[0],
                "reason": None, "detail": None}

    def snapshot(self):
        with self._lock:
            return dict(self._snap)

    def start(self):
        """Begin building; a no-op returning the current snapshot while a build is running."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return dict(self._snap)
            self._cancel = False
            self._snap = self._fresh()
            self._thread = threading.Thread(target=self._main, name="sandbox-prepare", daemon=True)
            self._thread.start()
            return dict(self._snap)

    def join(self, timeout=None):
        t = self._thread
        if t is not None:
            t.join(timeout)

    def cancel(self):
        with self._lock:
            if self._snap["state"] != "building" or self._thread is None:
                return
            self._cancel = True
            proc = self._proc
        if proc is not None:
            self._stop(proc)

    @staticmethod
    def _stop(proc):
        try:
            proc.terminate()
        except OSError:
            return

        def later():
            try:
                if proc.poll() is None:
                    proc.kill()
            except OSError:
                pass
        t = threading.Timer(3.0, later)
        t.daemon = True
        t.start()

    def _emit(self, **kw):
        with self._lock:
            self._snap.update(kw)
            snap = dict(self._snap)
        if self.on_change:
            try:
                self.on_change(snap)
            except Exception:
                pass

    def _spawn(self, args, stderr):
        with self._lock:
            if self._cancel:
                raise _Cancelled()
            try:
                proc = subprocess.Popen([self.docker] + args, stdout=subprocess.PIPE, stderr=stderr, text=True,
                                        errors="replace", env=docker_env(), stdin=subprocess.DEVNULL)
            except OSError as e:
                raise _Failed("docker", str(e)[:400])
            self._proc = proc
        return proc

    def _finish(self):
        with self._lock:
            self._proc = None
            if self._cancel:
                raise _Cancelled()

    def _build(self, extra, dockerfile, context, name):
        args = (["build", "--progress=plain", "--label", _LABEL, "--label", "klassify.sandbox.source=" + self.tag]
                + extra + ["-t", name, "-f", dockerfile, context])
        proc = self._spawn(args, subprocess.STDOUT)
        tail = ""
        try:
            for line in proc.stdout:
                tail = (tail + line)[-_TAIL_BYTES:]
        finally:
            proc.stdout.close()
        code = proc.wait()
        self._finish()
        if code != 0:
            raise _Failed(classify(tail), tail[-400:].strip())

    def _main(self):
        try:
            self._steps()
        except _Cancelled:
            self._emit(state="cancelled", reason="cancelled", detail=None)
            return
        except _Failed as e:
            self._record_failure(e.reason, e.detail)
            self._emit(state="failed", reason=e.reason, detail=e.detail)
            return
        except Exception as e:  # never leave the snapshot on "building"
            self._record_failure("other", str(e)[:400])
            self._emit(state="failed", reason="other", detail=str(e)[:400])
            return
        try:
            os.remove(_state_path(self.data_dir))
        except OSError:
            pass
        self._emit(state="done", step=len(STEPS), reason=None, detail=None)

    def _record_failure(self, reason, detail):
        try:
            _write_atomic(_state_path(self.data_dir), json.dumps(
                {"failed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "reason": reason,
                 "detail": detail}))
        except OSError:
            pass

    def _steps(self):
        sb = os.path.join(self.engine_dir, "sandbox")
        n = self.names
        root = os.path.join(self.data_dir, "sandbox")
        os.makedirs(root, exist_ok=True)

        def step(i):
            self._emit(step=i, step_name=STEPS[i - 1])

        step(1)
        self._build([], os.path.join(sb, "net", "Dockerfile"), os.path.join(sb, "net"), n["fakenet"])
        step(2)
        self._ca(n["fakenet"], root)
        step(3)
        self._build([], os.path.join(sb, "image", "Dockerfile"), sb, n["base"])
        step(4)
        ca_build = os.path.join(root, "ca-build")
        shutil.rmtree(ca_build, ignore_errors=True)
        os.makedirs(ca_build)
        shutil.copyfile(os.path.join(root, "ca", "sandbox-ca.crt"), os.path.join(ca_build, "sandbox-ca.crt"))
        self._build(["--build-arg", "BASE=" + n["base"]], os.path.join(sb, "image", "ca", "Dockerfile"),
                    ca_build, n["sandbox"])
        step(5)
        self._build(["--build-arg", "BASE=" + n["sandbox"]], os.path.join(sb, "image", "office", "Dockerfile"),
                    sb, n["office"])
        self._remove_old()

    def _ca(self, fakenet, root):
        cadir = os.path.join(root, "ca")
        crt, key = os.path.join(cadir, "sandbox-ca.crt"), os.path.join(cadir, "sandbox-ca.key")
        if os.path.isfile(crt) and os.path.isfile(key):
            return
        proc = self._spawn(["run", "--rm", "--network", "none", "--entrypoint", "openssl", fakenet, "req", "-x509",
                            "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "3650", "-subj",
                            "/CN=Klassify Sandbox Root CA", "-addext", "basicConstraints=critical,CA:TRUE",
                            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                            "-keyout", "/dev/stdout", "-out", "/dev/stdout"], subprocess.PIPE)
        out, err = proc.communicate()  # stdout holds the key: it goes to the two files and nowhere else
        self._finish()
        if proc.returncode != 0:
            err = err or ""
            raise _Failed(classify(err), err[-400:].strip())
        key_pem = re.search(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", out, re.S)
        crt_pem = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", out, re.S)
        if not key_pem or not crt_pem:
            raise _Failed("other", "openssl did not print a key and a certificate")
        key_text, crt_text = key_pem.group(0), crt_pem.group(0)
        del out, key_pem, crt_pem
        os.makedirs(cadir, mode=0o700, exist_ok=True)
        os.chmod(cadir, 0o700)
        for p in (crt, key):  # a lone half is never kept
            try:
                os.remove(p)
            except OSError:
                pass
        _write_atomic(key, key_text + "\n", 0o600)  # key first: a crash leaves one half, which regenerates both
        _write_atomic(crt, crt_text + "\n", 0o644)

    def _remove_old(self):
        keep = set(self.names.values())
        for name in _labelled(self.docker):
            if name in keep or "<none>" in name:
                continue
            _run(self.docker, ["image", "rm", name], timeout=60)
