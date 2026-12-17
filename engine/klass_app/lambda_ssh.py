"""ssh to a rented Lambda instance: the app's own key, a host key the app generated and pinned, the remote helper, and a
port-forward tunnel to vLLM.

ssh runs isolated from the user's configuration (no ~/.ssh, no agent, one known_hosts file the app writes). Secrets
(the Hugging Face token, the vLLM key, the Lambda key) go to the instance on stdin only; remote output is redacted
with every secret the engine knows before anyone stores or shows it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple, Union

SSH = "/usr/bin/ssh"
SSH_KEYGEN = "/usr/bin/ssh-keygen"
REMOTE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lambda_remote.sh")
REMOTE_PATH = "/home/ubuntu/klassify/remote.sh"
HOST_KEY_FAILED = "Host key verification failed"
SSH_DID_NOT_START = 127  # RemoteResult.code when the ssh binary could not be run (the shell's "not found")
VLLM_PORT = 8000
TUNNEL_START_SECONDS = 10.0
_FIELD = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


class SshError(Exception):
    """code: host_key_mismatch | unreachable | ssh_failed | tunnel_failed."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def ssh_path() -> str:
    return os.environ.get("KLASS_SSH") or SSH


# --- identity -------------------------------------------------------------------------------------------------------

def _lambda_dir(data_dir: str) -> str:
    return os.path.join(data_dir, "lambda")


def install_id(data_dir: str) -> str:
    """Eight hex characters that name this install in Lambda's key list. From the machine's MAC and the data folder;
    when uuid.getnode can only make up a random (multicast) number, a random id kept in install.json instead."""
    node = uuid.getnode()
    if not (node >> 40) & 1:
        seed = "%012x:%s" % (node, os.path.realpath(data_dir))
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]
    path = os.path.join(_lambda_dir(data_dir), "install.json")
    try:
        with open(path, encoding="utf-8") as f:
            stored = json.load(f).get("install_id")
        if isinstance(stored, str) and re.fullmatch(r"[0-9a-f]{8}", stored):
            return stored
    except (OSError, ValueError, AttributeError):
        pass
    fresh = uuid.uuid4().hex[:8]
    os.makedirs(_lambda_dir(data_dir), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"install_id": fresh}, f)
    os.replace(tmp, path)
    return fresh


def _keygen(*args: str) -> str:
    done = subprocess.run([SSH_KEYGEN, *args], capture_output=True, text=True, timeout=30)
    if done.returncode != 0:
        raise SshError("ssh_failed", "ssh-keygen failed")
    return done.stdout


def ensure_key(data_dir: str) -> Dict[str, str]:
    """The app's ed25519 key at <data>/lambda/ssh/id_ed25519 (0600 in a 0700 folder), made once."""
    directory = os.path.join(_lambda_dir(data_dir), "ssh")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    path = os.path.join(directory, "id_ed25519")
    if not os.path.exists(path):
        _keygen("-q", "-t", "ed25519", "-N", "", "-C", "klassify-" + install_id(data_dir), "-f", path)
    os.chmod(path, 0o600)
    public_path = path + ".pub"
    if not os.path.exists(public_path):
        public = _keygen("-y", "-f", path).strip()
        with open(public_path, "w", encoding="utf-8") as f:
            f.write(public + "\n")
    with open(public_path, encoding="utf-8") as f:
        public = f.read().strip()
    fingerprint = _keygen("-lf", public_path).split()[1]
    return {"path": path, "public": public, "fingerprint": fingerprint}


def fingerprint(data_dir: str) -> Optional[str]:
    """The app key's SHA256 fingerprint, or None while there is no key. It makes no key: ensure_key does."""
    public_path = os.path.join(_lambda_dir(data_dir), "ssh", "id_ed25519.pub")
    if not os.path.exists(public_path):
        return None
    try:
        return _keygen("-lf", public_path).split()[1]
    except (SshError, OSError, IndexError, subprocess.SubprocessError):
        return None


def new_host_key() -> Tuple[str, str]:
    """(private OpenSSH text, "ssh-ed25519 AAAA… klassify-host"), made in a temp folder that is removed afterwards."""
    directory = tempfile.mkdtemp(prefix="klassify-hostkey-")
    try:
        path = os.path.join(directory, "host")
        _keygen("-q", "-t", "ed25519", "-N", "", "-C", "klassify-host", "-f", path)
        with open(path, encoding="utf-8") as f:
            private = f.read()
        with open(path + ".pub", encoding="utf-8") as f:
            public = f.read().strip()
        return private, public
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def user_data(host_private: str, host_public: str) -> str:
    """cloud-config that gives the instance the host key we pinned and no other, so the first connection is verified."""
    private = "".join("    %s\n" % line for line in host_private.strip().splitlines())
    return ("#cloud-config\n"
            "ssh_deletekeys: true\n"
            "ssh_genkeytypes: []\n"
            "ssh_keys:\n"
            "  ed25519_private: |\n" + private +
            "  ed25519_public: " + host_public.strip() + "\n")


def write_known_hosts(path: str, ip: str, host_public: str) -> None:
    parts = host_public.split()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("%s %s %s\n" % (ip, parts[0], parts[1]))
    os.chmod(path, 0o600)


def free_port(preferred: Optional[int] = None) -> int:
    for port in ([preferred] if preferred else []) + [0]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return s.getsockname()[1]
    raise SshError("ssh_failed", "no free port")


def redact(text: str, values: List[str]) -> str:
    for value in sorted({v for v in values if v}, key=len, reverse=True):
        text = text.replace(value, "[key]")
    return text


# --- the instance ---------------------------------------------------------------------------------------------------

@dataclass
class RemoteResult:
    """code is ssh's exit status (SSH_DID_NOT_START when ssh could not run), or "host_key_mismatch" / "timeout".
    fields: the key=value lines of out."""
    code: Union[int, str]
    out: str
    err: str
    fields: Dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.code == 0


class Tunnel:
    def __init__(self, port: int, proc: "subprocess.Popen", errfile):
        self.port = port
        self._proc = proc
        self._err = errfile

    def alive(self) -> bool:
        return self._proc.poll() is None

    def close(self) -> None:
        """Close its stdin (the remote `cat` ends), then terminate, then kill after 3 s."""
        try:
            if self._proc.stdin:
                self._proc.stdin.close()
        except OSError:
            pass
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
        try:
            self._err.close()
        except OSError:
            pass


class Children:
    """The ssh processes one owner runs (a remote step can block for an hour), so it can end them all at once: the
    engine's shutdown. Once ended, no new one starts; a step asked for then fails as if ssh could not start."""

    def __init__(self):
        self._lock = threading.Lock()
        self._procs: set = set()
        self._ended = False

    @property
    def ended(self) -> bool:
        with self._lock:
            return self._ended

    def add(self, proc) -> bool:
        with self._lock:
            if self._ended:
                return False
            self._procs.add(proc)
            return True

    def discard(self, proc) -> None:
        with self._lock:
            self._procs.discard(proc)

    def end_all(self) -> None:
        with self._lock:
            self._ended = True
            procs = list(self._procs)
        for proc in procs:
            try:
                proc.kill()
            except OSError:
                pass


class Remote:
    def __init__(self, ip: str, key_path: str, known_hosts: str, hide: Callable[[], List[str]],
                 children: Optional[Children] = None):
        self.ip = ip
        self.key_path = key_path
        self.known_hosts = known_hosts
        self.hide = hide
        self.children = children
        if '"' in known_hosts:  # the path goes into ssh's option parser inside double quotes
            raise SshError("ssh_failed", "the known_hosts path holds a double quote")

    def _known_hosts_option(self) -> str:
        """ssh parses an -o value like a config line, where UserKnownHostsFile takes whitespace-separated files, so a
        path such as ~/Library/Application Support/... is quoted. ssh also expands %-tokens in it: % becomes %%."""
        return 'UserKnownHostsFile="%s"' % self.known_hosts.replace("%", "%%")

    def base_args(self) -> List[str]:
        return [ssh_path(), "-F", "/dev/null", "-i", self.key_path, "-o", "IdentitiesOnly=yes",
                "-o", "IdentityAgent=none", "-o", self._known_hosts_option(),
                "-o", "GlobalKnownHostsFile=/dev/null", "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes",
                "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
                "-o", "LogLevel=ERROR", "ubuntu@" + self.ip]

    @staticmethod
    def _env() -> Dict[str, str]:
        return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/"),
                "LANG": os.environ.get("LANG", "C")}

    def _redact(self, text: str) -> str:
        """Every secret hide() names, and the instance's IP (ssh names the host in its errors)."""
        return redact(text, list(self.hide()) + [self.ip])

    def _exec(self, command: str, stdin: bytes, timeout: float) -> RemoteResult:
        stopping = RemoteResult(SSH_DID_NOT_START, "", "ssh could not start: stopping")
        if self.children is not None and self.children.ended:
            return stopping
        try:
            proc = subprocess.Popen(self.base_args() + [command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, env=self._env())
        except OSError as e:  # no ssh binary (or not executable): a failed call like any other, not an exception
            return RemoteResult(SSH_DID_NOT_START, "", "ssh could not start: %s" % type(e).__name__)
        if self.children is not None and not self.children.add(proc):  # ended while it started
            proc.kill()
            proc.communicate()
            return stopping
        try:
            out, err = proc.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            code: Union[int, str] = "timeout"
        else:
            code = proc.returncode  # negative when Children.end_all() killed it
        finally:
            if self.children is not None:
                self.children.discard(proc)
        out_text = self._redact(out.decode("utf-8", "replace"))
        err_text = self._redact(err.decode("utf-8", "replace"))
        if HOST_KEY_FAILED in err_text:
            code = "host_key_mismatch"
        fields = {}
        for line in out_text.splitlines():
            m = _FIELD.match(line)
            if m:
                fields[m.group(1)] = m.group(2)
        return RemoteResult(code, out_text, err_text, fields)

    def upload_script(self) -> None:
        with open(REMOTE_SCRIPT, "rb") as f:
            data = f.read()
        res = self._exec("mkdir -p /home/ubuntu/klassify && cat > " + REMOTE_PATH, data, 60)
        if res.code != 0:
            raise SshError(*self._failure(res))

    @staticmethod
    def _failure(res: RemoteResult) -> Tuple[str, str]:
        if res.code == "host_key_mismatch":
            return "host_key_mismatch", "the instance's host key is not the one the app pinned"
        if res.code == 255:
            return "unreachable", res.err.strip()[:300]
        return "ssh_failed", res.err.strip()[:300]

    def run(self, step: str, args=(), stdin_lines=(), timeout: float = 600) -> RemoteResult:
        """One helper step; args may be numbers (max_len, tp), each is quoted as its str()."""
        command = "sudo -n bash " + REMOTE_PATH + " " + " ".join(shlex.quote(str(a)) for a in (step, *args))
        stdin = ("\n".join(stdin_lines) + "\n").encode("utf-8")
        return self._exec(command, stdin, timeout)

    def tunnel(self, local_port: int) -> Tunnel:
        """ssh -L 127.0.0.1:<port>:127.0.0.1:8000 with a remote `cat` on a pipe the engine holds: when the engine dies
        the pipe closes, `cat` ends and so does ssh, so no orphan keeps the port."""
        base = self.base_args()
        args = base[:-1] + ["-o", "ExitOnForwardFailure=yes", "-L",
                            "127.0.0.1:%d:127.0.0.1:%d" % (local_port, VLLM_PORT), base[-1], "cat > /dev/null"]
        errfile = tempfile.TemporaryFile()
        try:
            proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=errfile,
                                    env=self._env())
        except OSError as e:
            errfile.close()
            raise SshError("ssh_failed", "ssh could not start: %s" % type(e).__name__)
        tun = Tunnel(local_port, proc, errfile)
        deadline = time.time() + TUNNEL_START_SECONDS
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                socket.create_connection(("127.0.0.1", local_port), timeout=0.5).close()
                return tun
            except OSError:
                time.sleep(0.05)
        proc.poll()
        errfile.seek(0)
        err = self._redact(errfile.read().decode("utf-8", "replace"))
        tun.close()
        code = "host_key_mismatch" if HOST_KEY_FAILED in err else "tunnel_failed"
        raise SshError(code, err.strip()[:300])
