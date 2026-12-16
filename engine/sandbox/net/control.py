"""Host side of the fake internet: start the klass-fakenet container and its two networks, and drive its control API.

session.py uses this module as its `net`: network_args() for each sandbox's docker run, register() after a
container starts, update() when the world's web map changes, unregister() at close. The executor calls drain()
for the requests and DNS queries a session made. Stdlib only (Python 3.9+).

Layout: sandboxes and fakenet share NETWORK (--internal, no address on the host bridge, so the host is not
reachable either); fakenet's second leg is CTL_NETWORK, a plain bridge whose control port is published on
CTL_HOST only. Fakenet drops that leg's default route at start, so it reaches nothing beyond the two subnets.
"""
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
import secrets
import subprocess
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DOCKER = os.environ.get("SANDBOX_DOCKER", "docker")
IMAGE = os.environ.get("FAKENET_IMAGE", "klass-fakenet:latest")
NAME = os.environ.get("FAKENET_NAME", "klass-fakenet")
RUNTIME = os.environ.get("FAKENET_RUNTIME", "")
NETWORK = os.environ.get("FAKENET_NETWORK", "klass-sandnet")
SUBNET = ipaddress.ip_network(os.environ.get("FAKENET_SUBNET", "10.231.0.0/20"))
IP = os.environ.get("FAKENET_IP") or str(SUBNET[2])
IP_RANGE = str(list(SUBNET.subnets(prefixlen_diff=1))[1])   # sandboxes get the upper half, never fakenet's address
CTL_NETWORK = os.environ.get("FAKENET_CTL_NETWORK", "klass-fakenet-ctl")
CTL_SUBNET = ipaddress.ip_network(os.environ.get("FAKENET_CTL_SUBNET", "10.231.16.0/28"))
CTL_IP = str(CTL_SUBNET[2])
CTL_HOST = os.environ.get("FAKENET_CTL_HOST", "127.0.0.1")
CTL_PORT = int(os.environ.get("FAKENET_CTL_PORT", "8791"))
STATE = os.environ.get("FAKENET_STATE", os.path.join(HERE, "state"))
TOKEN_FILE = os.environ.get("FAKENET_TOKEN_FILE", os.path.join(STATE, "token"))
CA_DIR = os.environ.get("FAKENET_CA_DIR", os.path.join(HERE, "ca"))
RESOLV = os.path.join(STATE, "resolv.conf")
# Point each sandbox's /etc/resolv.conf straight at fakenet instead of Docker's 127.0.0.11, which needs NAT
# rules gVisor's netstack does not apply. "0" keeps Docker's resolver (it forwards to fakenet through --dns).
RESOLV_MOUNT = os.environ.get("FAKENET_RESOLV_MOUNT", "1") != "0"
LABEL = "klass.fakenet"
_ready = False
_token = None


class FakenetError(RuntimeError):
    """The fake internet could not be started or reached."""


def _docker(*args, env=None, timeout=60):
    try:
        r = subprocess.run([DOCKER, *args], capture_output=True, text=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise FakenetError(f"docker {args[0]} timed out") from e
    return r


def _check(r, what):
    if r.returncode != 0:
        raise FakenetError(f"{what}: {(r.stderr or r.stdout).strip()[-400:]}")
    return r.stdout.strip()


def token():
    """The control API's bearer token: FAKENET_TOKEN, else TOKEN_FILE (created on first use, mode 600)."""
    global _token
    if _token:
        return _token
    _token = os.environ.get("FAKENET_TOKEN", "").strip()
    if not _token:
        os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
        try:
            fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_urlsafe(32) + "\n")
        except FileExistsError:
            pass
        with open(TOKEN_FILE) as f:
            _token = f.read().strip()
    return _token


def _network(name, subnet, internal):
    r = _docker("network", "inspect", "-f", '{{.Internal}} {{range .IPAM.Config}}{{.Subnet}}{{end}} '
                '{{index .Options "com.docker.network.bridge.inhibit_ipv4"}}', name)
    want = [str(internal).lower(), str(subnet)] + (["true"] if internal else [])
    if r.returncode == 0:
        got = [w for w in r.stdout.split() if w != "<no value>"]
        if got != want:
            raise FakenetError(f"network {name} exists as {got}, expected {want} (internal, subnet, inhibit_ipv4); "
                               f"remove it (docker network rm {name}) once no container uses it")
        return
    args = ["network", "create", "--driver", "bridge", "--subnet", str(subnet), "--gateway", str(subnet[1]),
            "--label", f"{LABEL}=1"]
    if internal:
        args += ["--internal", "--ip-range", IP_RANGE, "-o", "com.docker.network.bridge.inhibit_ipv4=true"]
    r = _docker(*args, name)
    if r.returncode != 0 and "already exists" not in r.stderr:
        _check(r, f"cannot create network {name}")


def _config_hash(image_id, ca_cert):
    parts = [image_id, NETWORK, IP, CTL_NETWORK, CTL_IP, CTL_HOST, str(CTL_PORT), RUNTIME,
             hashlib.sha256(token().encode()).hexdigest(), hashlib.sha256(ca_cert.encode()).hexdigest()]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def _api(method, path, body=None, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    conn = http.client.HTTPConnection(CTL_HOST, CTL_PORT, timeout=timeout)
    try:
        conn.request(method, path, body=data, headers={"Authorization": f"Bearer {token()}",
                                                       "Content-Type": "application/json"})
        r = conn.getresponse()
        raw = r.read()
    except OSError as e:
        raise FakenetError(f"fakenet control API unreachable at {CTL_HOST}:{CTL_PORT}: {e}") from e
    finally:
        conn.close()
    if r.status != 200:
        raise FakenetError(f"fakenet {method} {path}: HTTP {r.status} {raw[:200]!r}")
    return json.loads(raw)


def health():
    return _api("GET", "/v1/health", timeout=3)


def ensure_running(timeout=30):
    """Create the networks and start the fakenet container unless it already runs with this configuration."""
    global _ready
    os.makedirs(STATE, exist_ok=True)
    with open(os.path.join(STATE, "lock"), "w") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        with open(os.path.join(CA_DIR, "sandbox-ca.crt")) as f:
            ca_cert = f.read()
        with open(os.path.join(CA_DIR, "sandbox-ca.key")) as f:
            ca_key = f.read()
        image_id = _check(_docker("image", "inspect", "-f", "{{.Id}}", IMAGE),
                          f"image {IMAGE} not found (build it with sandbox/build.sh)")
        _network(NETWORK, SUBNET, internal=True)
        _network(CTL_NETWORK, CTL_SUBNET, internal=False)
        want = _config_hash(image_id, ca_cert)
        r = _docker("inspect", "-f", '{{.State.Running}} {{index .Config.Labels "klass.fakenet.config"}}', NAME)
        if r.stdout.strip() != f"true {want}":
            _docker("rm", "-f", NAME)
            args = ["create", "--name", NAME, "--label", f"{LABEL}=1", "--label", f"{LABEL}.config={want}",
                    "--network", NETWORK, "--ip", IP, "--dns", IP, "--restart", "unless-stopped",
                    "--read-only", "--tmpfs", "/run/fakenet:size=64m,uid=65534,gid=65534,mode=700",
                    "--tmpfs", "/tmp:size=16m", "--cap-drop", "ALL", "--cap-add", "NET_ADMIN",
                    "--cap-add", "NET_BIND_SERVICE", "--cap-add", "SETUID", "--cap-add", "SETGID",
                    "--security-opt", "no-new-privileges", "--sysctl", "net.ipv4.ip_forward=0",
                    "--memory", "1g", "--pids-limit", "1024", "-p", f"{CTL_HOST}:{CTL_PORT}:8080",
                    "-e", f"FAKENET_IP={IP}", "-e", f"FAKENET_CTL_IP={CTL_IP}", "-e", "FAKENET_CTL_PORT=8080",
                    # values come from the CLI's environment, so the key never shows in a process list
                    "-e", "FAKENET_TOKEN", "-e", "FAKENET_CA_CERT", "-e", "FAKENET_CA_KEY"]
            if RUNTIME:
                args += ["--runtime", RUNTIME]
            env = {**os.environ, "FAKENET_TOKEN": token(), "FAKENET_CA_CERT": ca_cert, "FAKENET_CA_KEY": ca_key}
            _check(_docker(*args, IMAGE, env=env), "cannot create the fakenet container")
            _check(_docker("network", "connect", "--ip", CTL_IP, CTL_NETWORK, NAME), "cannot attach the control network")
            _check(_docker("start", NAME), "cannot start fakenet")
        deadline, err = time.time() + timeout, None
        while time.time() < deadline:
            try:
                h = health()
                break
            except FakenetError as e:
                err = e
                if _docker("inspect", "-f", "{{.State.Running}}", NAME).stdout.strip() != "true":
                    logs = _docker("logs", "--tail", "20", NAME).stderr
                    raise FakenetError(f"fakenet exited: {logs.strip()[-400:]}") from e
                time.sleep(0.2)
        else:
            raise FakenetError(f"fakenet did not become healthy: {err}")
        tmp = RESOLV + ".tmp"
        with open(tmp, "w") as f:
            f.write(f"# KLASS sandbox: every name resolves through the fake internet\nnameserver {IP}\n"
                    "options timeout:2 attempts:2\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, RESOLV)
        _ready = True
        return h


def shutdown():
    """Remove the fakenet container and both networks (sandboxes on the network must be gone first)."""
    global _ready
    _ready = False
    _docker("rm", "-f", NAME)
    for n in (NETWORK, CTL_NETWORK):
        r = _docker("network", "rm", n)
        if r.returncode != 0 and "not found" not in r.stderr.lower():
            raise FakenetError(f"cannot remove network {n}: {r.stderr.strip()[-300:]}")


def network_args():
    """docker run args that put a sandbox on the fake internet: its network, and fakenet as its only DNS."""
    if not _ready:
        ensure_running()
    args = ["--network", NETWORK, "--dns", IP, "--dns-search", "."]
    if RESOLV_MOUNT:
        args += ["--mount", f"type=bind,source={RESOLV},target=/etc/resolv.conf,readonly"]
    return args


def register(session_id, ips, web):
    """Attribute traffic from these addresses (all of the session's containers) to the session; serve its web map."""
    _api("PUT", f"/v1/sessions/{session_id}", {"ips": list(ips), "web": web or {}})


def update(session_id, web):
    _api("PUT", f"/v1/sessions/{session_id}/web", {"web": web or {}})


def drain(session_id):
    """The session's request, TLS and DNS records since the last drain, oldest first."""
    return _api("POST", f"/v1/sessions/{session_id}/drain")["records"]


def unregister(session_id):
    """Forget the session; returns the records it had not drained."""
    return _api("DELETE", f"/v1/sessions/{session_id}")["records"]
