"""Build the four sandbox images on the user's machine, with a CA made once per install.

fakenet and base hold no CA: every install on a daemon shares them, tagged with the source tag. sandbox (the CA layer)
and office carry the install's CA, so their tag is <source tag>-<CA fingerprint>: one install's build never retags or
removes another's, and its sandboxes never trust another install's CA. `names_for` is the one place names come from.
"""
import hashlib
import json
import os
import re
import signal
import shutil
import subprocess
import threading
import time

from klass_app.sandbox_docker import docker_env

STEPS = ("fakenet", "ca", "base", "ca_layer", "office")
CA_FREE = ("fakenet", "base")  # the images that hold no CA
_LABEL = "klassify.sandbox=1"
_TAIL_BYTES = 8192
_NETWORK = ("Temporary failure resolving", "Could not resolve", "i/o timeout", "TLS handshake timeout",
            "connection refused", "Failed to fetch", "no such host", "network is unreachable", "dial tcp")


def image_names(tag, ca_fp):
    """The four names for source tag `tag` and the CA whose fingerprint is `ca_fp` (see names_for)."""
    with_ca = "%s-%s" % (tag, ca_fp)
    return {"fakenet": "klassify-fakenet:" + tag, "base": "klassify-sandbox-base:" + tag,
            "sandbox": "klassify-sandbox:" + with_ca, "office": "klassify-sandbox-office:" + with_ca}


def _ca_paths(data_dir):
    cadir = os.path.join(data_dir, "sandbox", "ca")
    return os.path.join(cadir, "sandbox-ca.crt"), os.path.join(cadir, "sandbox-ca.key")


def install_ca(data_dir):
    """The fingerprint of this install's CA, or None while it has none (both halves are needed; a lone half is
    remade by the next prepare)."""
    crt, key = _ca_paths(data_dir)
    if not os.path.isfile(key):
        return None
    return ca_fingerprint(crt)


def names_for(data_dir, tag):
    """This install's four image names, or None before its CA exists (prepare's ca step makes it, then names them).
    Status, Prepare and the executor's environment (through the manager) all take their names from here."""
    fp = install_ca(data_dir)
    return image_names(tag, fp) if fp else None


def _run(docker, args, timeout=30):
    try:
        p = subprocess.run([docker] + args, capture_output=True, text=True, timeout=timeout, env=docker_env())
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def _labelled(docker, *more):
    """repo:tag of every klassify.sandbox=1 image that also carries each label in `more` (docker ANDs the filters)."""
    flt = [x for label in (_LABEL,) + more for x in ("--filter", "label=" + label)]
    out = _run(docker, ["image", "ls"] + flt + ["--format", "{{.Repository}}:{{.Tag}}"])
    return [l.strip() for l in (out or "").splitlines() if l.strip() and "<none>" not in l]


def ca_fingerprint(crt_path):
    """First 16 hex of sha256 of the crt bytes, or None when unreadable."""
    try:
        with open(crt_path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()[:16]
    except OSError:
        return None


def _ca_matches(docker, names, want):
    """A second guard behind the name: the CA-bearing images carry the CA label `want`."""
    for key in ("sandbox", "office"):
        raw = _run(docker, ["image", "inspect", "--format", "{{json .Config.Labels}}", names[key]])
        try:
            labels = json.loads(raw) if raw else None
        except ValueError:
            labels = None
        if not isinstance(labels, dict) or labels.get("klassify.sandbox.ca") != want:
            return False
    return True


_UNITS = {"B": 1, "KB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3, "TB": 1000 ** 4, "PB": 1000 ** 5}


def parse_size(text):
    """Bytes in Docker's human size ("1.4GB", "214MB", "5.3kB", "0B": go-units, decimal), or None."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([A-Za-z]+)\s*", text or "")
    unit = _UNITS.get(m.group(2).upper()) if m else None
    return None if unit is None else int(round(float(m.group(1)) * unit))


def _disk_size(docker, name):
    """Unpacked size of one image, counting its parent layers. `image inspect .Size` is that on the classic image store
    but the compressed content size on the containerd one (Docker Engine 29 default), so ask `image ls` first, which
    prints the unpacked size on both, and keep inspect as the fallback. None when neither answers."""
    out = _run(docker, ["image", "ls", "--filter", "reference=" + name, "--format", "{{.Size}}"])
    size = parse_size(out.splitlines()[0]) if out else None
    if size is None:
        try:
            size = int(_run(docker, ["image", "inspect", "--format", "{{.Size}}", name]))
        except (TypeError, ValueError):
            return None
    return size


def status(docker, tag, data_dir):
    """{"state", "images" {name: id}, "size_bytes", "names"}. ready: this install's four images exist, and the CA-bearing
    ones carry its CA. stale: not ready, but an image built for this install's CA under an older tag exists (the app
    changed). none otherwise, and always before the install has a CA (names None)."""
    names = names_for(data_dir, tag)
    if names is None:
        return {"state": "none", "images": {}, "size_bytes": None, "names": None}
    fp = install_ca(data_dir)
    images = {}
    if docker:
        for name in names.values():
            iid = _run(docker, ["image", "inspect", "--format", "{{.Id}}", name])
            if iid:
                images[name] = iid
    out = {"state": "none", "images": images, "size_bytes": None, "names": names}
    if len(images) == len(names) and _ca_matches(docker, names, fp):
        total = 0  # .Size counts parent layers: office already holds sandbox and base, so add only fakenet
        for name in (names["office"], names["fakenet"]):
            size = _disk_size(docker, name)
            if size is None:
                return dict(out, state="ready")
            total += size
        return dict(out, state="ready", size_bytes=total)
    if docker and set(_labelled(docker, "klassify.sandbox.ca=" + fp)) - set(names.values()):
        return dict(out, state="stale")
    return out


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


def _write_atomic(path, text, mode=0o644, exclusive=False):
    tmp = "%s.%d.tmp" % (path, os.getpid())
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if exclusive:
        try:
            os.remove(tmp)
        except OSError:
            pass
        flags |= os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, mode)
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
        self.names = names_for(data_dir, tag)  # None until the ca step has made the CA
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
        """SIGTERM the child's whole process group (buildx holds the pipe), SIGKILL after 3 s."""
        def sig(n):
            try:
                os.killpg(proc.pid, n)
            except OSError:
                pass
        sig(signal.SIGTERM)

        def later():
            sig(signal.SIGKILL)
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
            if not self.docker:
                raise _Failed("docker", "docker was not found")
            try:
                proc = subprocess.Popen([self.docker] + args, stdout=subprocess.PIPE, stderr=stderr, text=True,
                                        errors="replace", env=docker_env(), stdin=subprocess.DEVNULL,
                                        start_new_session=True)
            except OSError as e:
                raise _Failed("docker", str(e)[:400])
            self._proc = proc
        return proc

    def _finish(self):
        with self._lock:
            self._proc = None
            if self._cancel:
                raise _Cancelled()

    def _build(self, extra, dockerfile, context, name, labels=()):
        args = (["build", "--progress=plain", "--label", _LABEL, "--label", "klassify.sandbox.source=" + self.tag]
                + [x for l in labels for x in ("--label", l)] + extra + ["-t", name, "-f", dockerfile, context])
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
        shared = image_names(self.tag, "")  # only the CA-free names, until the CA exists
        root = os.path.join(self.data_dir, "sandbox")
        os.makedirs(root, exist_ok=True)

        def step(i):
            with self._lock:
                if self._cancel:
                    raise _Cancelled()
            self._emit(step=i, step_name=STEPS[i - 1])

        step(1)
        self._build([], os.path.join(sb, "net", "Dockerfile"), os.path.join(sb, "net"), shared["fakenet"])
        step(2)
        self._ca(shared["fakenet"], root)
        fp, n = install_ca(self.data_dir), names_for(self.data_dir, self.tag)
        if n is None:
            raise _Failed("other", "the sandbox CA was not found after it was made")
        with self._lock:
            self.names = n
        step(3)
        self._build([], os.path.join(sb, "image", "Dockerfile"), sb, n["base"])
        step(4)
        ca_build = os.path.join(root, "ca-build")
        shutil.rmtree(ca_build, ignore_errors=True)
        os.makedirs(ca_build)
        shutil.copyfile(os.path.join(root, "ca", "sandbox-ca.crt"), os.path.join(ca_build, "sandbox-ca.crt"))
        ca_label = ["klassify.sandbox.ca=" + fp]
        self._build(["--build-arg", "BASE=" + n["base"]], os.path.join(sb, "image", "ca", "Dockerfile"),
                    ca_build, n["sandbox"], ca_label)
        step(5)
        self._build(["--build-arg", "BASE=" + n["sandbox"]], os.path.join(sb, "image", "office", "Dockerfile"),
                    sb, n["office"], ca_label)
        self._remove_old(fp)

    def _ca(self, fakenet, root):
        cadir = os.path.join(root, "ca")
        crt, key = _ca_paths(self.data_dir)
        if os.path.isfile(crt) and os.path.isfile(key):
            os.chmod(cadir, 0o700)
            return
        proc = self._spawn(["run", "--rm", "--log-driver", "none", "--network", "none", "--entrypoint", "openssl", fakenet, "req", "-x509",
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
        _write_atomic(key, key_text + "\n", 0o600, exclusive=True)  # key first: a crash leaves one half, which regenerates both
        _write_atomic(crt, crt_text + "\n", 0o644)

    def _remove_old(self, fp):
        """Untag what this install no longer uses, and nothing of another install's: its own CA-bearing images (its CA
        label) under another tag, and CA-free images of another source tag. An image a container uses is refused by
        docker; the error is ignored."""
        keep = set(self.names.values())
        free_repos = {self.names[k].rpartition(":")[0] for k in CA_FREE}
        old = [name for name in _labelled(self.docker, "klassify.sandbox.ca=" + fp) if name not in keep]
        for name in _labelled(self.docker):
            repo, _, tag = name.rpartition(":")
            if repo in free_repos and tag != self.tag and name not in old:
                old.append(name)
        for name in old:
            with self._lock:
                if self._cancel:
                    raise _Cancelled()
            _run(self.docker, ["image", "rm", name], timeout=60)
