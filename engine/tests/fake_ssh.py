#!/usr/bin/env python3
"""A fake `ssh` for engine tests, in the shape of fake_docker.py. Answers come from a JSON state file.

`install(tmpdir, state)` writes tmpdir/ssh_state.json and an executable `ssh` wrapper with that state path baked in;
it returns the wrapper's path (tests point KLASS_SSH at it). `edit(state_path, fn)` changes the state under the fake's lock.

It understands the three commands the engine sends:
  sudo -n bash /home/ubuntu/klassify/remote.sh <step> <args>  -> prints steps[step]["out"], exits steps[step]["code"]
  mkdir -p /home/ubuntu/klassify && cat > .../remote.sh        -> reads the script from stdin (step "upload")
  bash -c '... docker logs klassify-vllm ...' (key on stdin) -> step "log_key_count": prints the count it is given ("0")
  cat > /dev/null  with -L 127.0.0.1:P:127.0.0.1:8000          -> serves tests/fake_vllm.py on P until stdin ends, or
                                                                   until drop_tunnels turns true (then exit 255)
State keys (DEFAULTS below):
  steps           {name: {"out", "err", "code", "seconds"}}; a test may give only the fields it changes
  vllm            what the fake vLLM answers (see fake_vllm.py)
  known_hosts     the file(s) named by -o UserKnownHostsFile (split the way OpenSSH splits a config line) must exist and
                  hold a line for the target's IP, else "Host key verification failed." (exit 255)
  connect_fail    true -> "Connection refused", exit 255
  host_key_mismatch  true -> "Host key verification failed.", exit 255
  drop_tunnels    true -> a running tunnel exits 255 within 0.1 s
  calls_file      path; every call appends {"argv", "step", "stdin_sha256", "stdin_len", "env_keys"} as one JSON line
"""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import sys
import threading
import time

STATE_NAME = "ssh_state.json"
REMOTE_PATH = "/home/ubuntu/klassify/remote.sh"
DEFAULT_STEPS = {
    "gpu": {"out": "driver=580.65.06\ngpus=1\ngpu_name=NVIDIA RTX A6000\ngpu_mem_mib=49140\n"},
    "pull": {"out": "image_id=sha256:0a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f9\n"},
    "watchdog_install": {"out": "watchdog=1\n"},
    "watchdog_remove": {"out": "watchdog=0\n"},
    "heartbeat": {"out": ""},
    "watchdog_decide": {"out": "wait\n"},
    "watchdog_tick": {"out": ""},
    "download": {"out": "token_cleared=1\nweights=1\n"},
    "progress": {"out": "bytes=0\n"},
    "vllm_start": {"out": "container=klassify-vllm\n"},
    "vllm_restart": {"out": "container=klassify-vllm\n"},
    "vllm_info": {"out": "image_digest=sha256:20fdb089454afbb324efa4110a2c025ff7b27cc1a086e07aa580b18df8ad1ce1\nrunning=1\nrestarts=0\nstate=running\n"},
    "vllm_log": {"out": "INFO: Application startup complete.\n"},
    "upload": {"out": ""},
    "log_key_count": {"out": "0\n"},
}
DEFAULTS = {
    "steps": {},
    "vllm": {"model": "Qwen/Qwen2.5-1.5B-Instruct", "behaves_as": "fake-good", "max_model_len": 32768,
             "version": "0.34.0", "health": True, "delay": 0},
    "connect_fail": False,
    "host_key_mismatch": False,
    "drop_tunnels": False,
    "calls_file": None,
}
_WRAPPER = """#!%(python)s
import sys
sys.path[:0] = [%(tests)r, %(engine)r]
import fake_ssh
sys.exit(fake_ssh.main(%(state)r, sys.argv[1:]))
"""


def install(tmpdir, state):
    """Write the state file and an executable `ssh` into tmpdir; return the ssh path."""
    merged = json.loads(json.dumps(DEFAULTS))
    merged.update(state or {})
    state_path = os.path.join(tmpdir, STATE_NAME)
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(merged, f)
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(tmpdir, "ssh")
    with open(path, "w", encoding="utf-8") as f:
        f.write(_WRAPPER % {"python": sys.executable, "tests": here, "engine": os.path.dirname(here),
                            "state": state_path})
    os.chmod(path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    return path


def _load(state_path):
    with open(state_path, encoding="utf-8") as f:
        st = json.load(f)
    for k, v in DEFAULTS.items():
        st.setdefault(k, v)
    return st


@contextlib.contextmanager
def _locked(state_path):
    fd = os.open(state_path + ".lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def edit(state_path, fn):
    """Load the state at state_path, let fn change it in place, write it back atomically, under the fake's lock."""
    with _locked(state_path):
        with open(state_path, encoding="utf-8") as f:
            st = json.load(f)
        fn(st)
        tmp = "%s.%d.edit" % (state_path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(tmp, state_path)


def _record(path, entry):
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, (json.dumps(entry) + "\n").encode("utf-8"))  # one O_APPEND write per line
    finally:
        os.close(fd)


_OPTS_WITH_VALUE = {"-F", "-i", "-o", "-L", "-p", "-l", "-b", "-c", "-D", "-E", "-e", "-I", "-J", "-m", "-O", "-Q",
                    "-R", "-S", "-W", "-w"}


def _parse(argv):
    """(forward spec or None, remote command string, UserKnownHostsFile value or None, target) from an ssh argv."""
    forward = None
    known_hosts = None
    i = 0
    target_at = None
    while i < len(argv):
        a = argv[i]
        if a in _OPTS_WITH_VALUE:
            if a == "-L" and i + 1 < len(argv):
                forward = argv[i + 1]
            if a == "-o" and i + 1 < len(argv) and argv[i + 1].startswith("UserKnownHostsFile="):
                known_hosts = argv[i + 1][len("UserKnownHostsFile="):]
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        target_at = i
        break
    command = " ".join(argv[target_at + 1:]) if target_at is not None else ""
    target = argv[target_at] if target_at is not None else ""
    return forward, command, known_hosts, target


def _host_known(value, target):
    """Whether OpenSSH would find the target's address in the files `UserKnownHostsFile=<value>` names."""
    ip = target.rpartition("@")[2]
    try:
        files = shlex.split(value or "")
    except ValueError:
        return False
    for path in files:
        path = path.replace("%%", "%")
        try:
            with open(path, encoding="utf-8") as f:
                if any(line.split(" ")[0] == ip for line in f):
                    return True
        except OSError:
            continue
    return False


def main(state_path, argv):
    st = _load(state_path)
    forward, command, known_hosts, target = _parse(argv)
    step = None
    match = re.match(r"^sudo -n bash %s (.*)$" % re.escape(REMOTE_PATH), command)
    if match:
        step = shlex.split(match.group(1))[0]
    elif command.startswith("mkdir -p /home/ubuntu/klassify && cat >"):
        step = "upload"
    elif "docker logs klassify-vllm" in command:  # the live test's count of the server key in the container log
        step = "log_key_count"
    elif forward:
        step = "tunnel"
    stdin = b"" if step == "tunnel" else sys.stdin.buffer.read()
    if st.get("calls_file"):
        _record(st["calls_file"], {"argv": argv, "step": step, "stdin_sha256": hashlib.sha256(stdin).hexdigest(),
                                   "stdin_len": len(stdin), "env_keys": sorted(os.environ)})
    if st["connect_fail"]:
        sys.stderr.write("ssh: connect to host 203.0.113.10 port 22: Connection refused\n")
        return 255
    if st["host_key_mismatch"]:
        sys.stderr.write("Host key verification failed.\n")
        return 255
    if not _host_known(known_hosts, target):
        sys.stderr.write("Host key verification failed.\n")
        return 255
    if step == "tunnel":
        return _tunnel(state_path, forward)
    spec = dict(DEFAULT_STEPS.get(step, {}))
    spec.update(st["steps"].get(step) or {})
    if not spec and step is None:
        sys.stderr.write("fake ssh: unsupported command %r\n" % (command,))
        return 127
    if spec.get("seconds"):
        time.sleep(float(spec["seconds"]))
    sys.stdout.write(spec.get("out", ""))
    sys.stderr.write(spec.get("err", ""))
    return int(spec.get("code", 0))


def _tunnel(state_path, forward):
    try:
        import fake_vllm
    except ImportError:
        from tests import fake_vllm
    m = re.match(r"^127\.0\.0\.1:(\d+):127\.0\.0\.1:8000$", forward or "")
    if not m:
        sys.stderr.write("fake ssh: unsupported forward %r\n" % (forward,))
        return 255
    try:
        server = fake_vllm.serve(state_path, int(m.group(1)))
    except OSError as e:
        sys.stderr.write("Could not request local forwarding: %s\n" % e)
        return 255
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ended = threading.Event()

    def watch_stdin():
        try:
            sys.stdin.buffer.read()
        finally:
            ended.set()

    threading.Thread(target=watch_stdin, daemon=True).start()
    code = 0
    while not ended.is_set():
        if _load(state_path)["drop_tunnels"]:
            code = 255
            break
        time.sleep(0.1)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)  # a daemon thread still blocked on stdin must not make the interpreter's shutdown hang or complain
