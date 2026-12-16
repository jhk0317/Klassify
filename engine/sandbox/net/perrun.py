"""A run's own fake internet (SANDBOX_ISOLATION=per-run): one --internal network and one fakenet container per session.

For a Docker host where net/isolate.py cannot run (no root in the VM, as on a desktop). Instead of every session
sharing klass-sandnet behind an iptables rule, a session's sandboxes sit on klassify-run-<sid>, whose only other
member is the session's own fakenet, klassify-fakenet-<sid>. Runs share no network, so they cannot reach each other.
Each network is a /27 from POOL: the gateway .1 (no address on the host side: inhibit_ipv4), fakenet .2, sandboxes in
the upper /28. Fakenet's control API sits on the shared plain bridge CTL_NETWORK, published on a random 127.0.0.1
port, with a token of its own; fakenet drops that leg's default route at start, as with net/control.py.

RunNet offers what Session and the executor call on net/control.py (network_args, register, update, drain,
unregister), plus close(). Stdlib only (Python 3.9+), and no fcntl: one module lock serialises the address picks.
"""
import http.client
import ipaddress
import json
import os
import secrets
import subprocess
import threading
import time

DOCKER = os.environ.get("SANDBOX_DOCKER", "docker")
RUNTIME = os.environ.get("FAKENET_RUNTIME", "")
LABEL = "klass.sandbox"
POOL = ipaddress.ip_network("10.231.32.0/19")         # one /27 per run
CTL_NETWORK = "klassify-fakenet-ctl"                 # shared by every run's fakenet; created once, never removed here
CTL_SUBNET = ipaddress.ip_network("10.231.64.0/24")
CTL_HOST = "127.0.0.1"
_pick = threading.Lock()  # a subnet or control address stays picked until docker holds it


class PerRunError(RuntimeError):
    """A run's fake internet could not be started or reached."""


def _docker(*args, env=None, timeout=60):
    try:
        return subprocess.run([DOCKER, *args], capture_output=True, text=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise PerRunError(f"docker {args[0]} timed out") from e


def _check(r, what):
    if r.returncode != 0:
        raise PerRunError(f"{what}: {(r.stderr or r.stdout).strip()[-400:]}")
    return r.stdout.strip()


def _used_subnets():
    ids = _docker("network", "ls", "-q").stdout.split()
    r = _docker("network", "inspect", "-f", "{{range .IPAM.Config}}{{.Subnet}} {{end}}", *ids) if ids else None
    out = []
    for s in (r.stdout.split() if r else []):
        try:
            out.append(ipaddress.ip_network(s, strict=False))
        except ValueError:
            pass
    return [n for n in out if n.version == 4]


def _ensure_ctl_network():
    r = _docker("network", "inspect", "-f", "{{.Internal}} {{range .IPAM.Config}}{{.Subnet}}{{end}}", CTL_NETWORK)
    if r.returncode == 0:
        if r.stdout.split() != ["false", str(CTL_SUBNET)]:
            raise PerRunError(f"network {CTL_NETWORK} exists as {r.stdout.split()}, expected a plain bridge on "
                              f"{CTL_SUBNET}; remove it (docker network rm {CTL_NETWORK}) once no container uses it")
        return
    r = _docker("network", "create", "--driver", "bridge", "--subnet", str(CTL_SUBNET), "--gateway", str(CTL_SUBNET[1]),
                CTL_NETWORK)
    if r.returncode != 0 and "already exists" not in r.stderr:
        _check(r, f"cannot create network {CTL_NETWORK}")


def _free_ctl_ip():
    r = _docker("network", "inspect", "-f", "{{range .Containers}}{{.IPv4Address}} {{end}}", CTL_NETWORK)
    used = {a.split("/")[0] for a in _check(r, f"cannot inspect network {CTL_NETWORK}").split()}
    for host in CTL_SUBNET.hosts():
        if host != CTL_SUBNET[1] and str(host) not in used:
            return str(host)
    raise PerRunError(f"no free address left on {CTL_NETWORK}")


class RunNet:
    def __init__(self, sid, *, ca_dir, image, owner=""):
        self.sid, self.ca_dir, self.image, self.owner = sid, ca_dir, image, owner
        self.network, self.container = f"klassify-run-{sid}", f"klassify-fakenet-{sid}"
        self.subnet = self.ip = self.ctl_ip = self.ctl_port = None
        self._token = None
        self._closed = False
        self._lock = threading.RLock()

    def _labels(self):
        return ["--label", f"{LABEL}=1"] + (["--label", f"{LABEL}.owner={self.owner}"] if self.owner else [])

    # --- start ---------------------------------------------------------------------------------------
    def network_args(self):
        """docker run args that put a sandbox on this run's network with its fakenet as the only DNS. The first
        call creates both and waits for fakenet's control API."""
        with self._lock:
            if self._closed:
                raise PerRunError(f"the fake internet of {self.sid} is closed")
            if self.ctl_port is None:
                try:
                    self._start()
                except Exception:  # leave nothing half made; the next call starts afresh
                    self.subnet = self.ip = self.ctl_ip = self.ctl_port = self._token = None
                    try:
                        self._remove()
                    except Exception:
                        pass
                    raise
            return ["--network", self.network, "--dns", self.ip, "--dns-search", "."]

    def _start(self, timeout=30):
        with open(os.path.join(self.ca_dir, "sandbox-ca.crt")) as f:
            ca_cert = f.read()
        with open(os.path.join(self.ca_dir, "sandbox-ca.key")) as f:
            ca_key = f.read()
        _check(_docker("image", "inspect", "-f", "{{.Id}}", self.image),
               f"image {self.image} not found (build it with sandbox/build.sh)")
        with _pick:
            subnet = self._create_network()
        ip, token = str(subnet[2]), secrets.token_urlsafe(32)
        with _pick:
            _ensure_ctl_network()
            ctl_ip = _free_ctl_ip()
            args = ["create", "--name", self.container, *self._labels(),
                    "--network", self.network, "--ip", ip, "--dns", ip,
                    "--read-only", "--tmpfs", "/run/fakenet:size=64m,uid=65534,gid=65534,mode=700",
                    "--tmpfs", "/tmp:size=16m", "--cap-drop", "ALL", "--cap-add", "NET_ADMIN",
                    "--cap-add", "NET_BIND_SERVICE", "--cap-add", "SETUID", "--cap-add", "SETGID",
                    "--security-opt", "no-new-privileges", "--sysctl", "net.ipv4.ip_forward=0",
                    "--memory", "128m", "--pids-limit", "256", "-p", f"{CTL_HOST}::8080",
                    "-e", f"FAKENET_IP={ip}", "-e", f"FAKENET_CTL_IP={ctl_ip}", "-e", "FAKENET_CTL_PORT=8080",
                    # values come from the CLI's environment, so the key never shows in a process list
                    "-e", "FAKENET_TOKEN", "-e", "FAKENET_CA_CERT", "-e", "FAKENET_CA_KEY"]
            if RUNTIME:
                args += ["--runtime", RUNTIME]
            env = {**os.environ, "FAKENET_TOKEN": token, "FAKENET_CA_CERT": ca_cert, "FAKENET_CA_KEY": ca_key}
            _check(_docker(*args, self.image, env=env), f"cannot create {self.container}")
            _check(_docker("network", "connect", "--ip", ctl_ip, CTL_NETWORK, self.container),
                   f"cannot attach {self.container} to {CTL_NETWORK}")
            _check(_docker("start", self.container), f"cannot start {self.container}")  # the address is held from here
        published = _check(_docker("port", self.container, "8080/tcp"), f"no control port on {self.container}")
        port = next((int(p.rsplit(":", 1)[1]) for p in published.split() if p.startswith(CTL_HOST + ":")), None)
        if port is None:
            raise PerRunError(f"{self.container} publishes its control port as {published!r}")
        self.subnet, self.ip, self.ctl_ip, self.ctl_port, self._token = str(subnet), ip, ctl_ip, port, token
        deadline = time.time() + timeout
        while True:
            try:
                return self._api("GET", "/v1/health", timeout=3)
            except PerRunError as e:
                if _docker("inspect", "-f", "{{.State.Running}}", self.container).stdout.strip() != "true":
                    logs = _docker("logs", "--tail", "20", self.container).stderr
                    raise PerRunError(f"{self.container} exited: {logs.strip()[-400:]}") from e
                if time.time() > deadline:
                    raise PerRunError(f"{self.container} did not become healthy: {e}") from e
                time.sleep(0.2)

    def _create_network(self):
        """The first free /27 in POOL, as an --internal network with no address on the host side."""
        used = _used_subnets()
        for block in POOL.subnets(new_prefix=27):
            if any(block.overlaps(u) for u in used):
                continue
            r = _docker("network", "create", "--driver", "bridge", "--internal",
                        "-o", "com.docker.network.bridge.inhibit_ipv4=true", "--subnet", str(block),
                        "--gateway", str(block[1]), "--ip-range", str(list(block.subnets(prefixlen_diff=1))[1]),
                        *self._labels(), self.network)
            if r.returncode == 0:
                return block
            if "pool overlaps" not in r.stderr.lower():  # taken since we looked: try the next block
                _check(r, f"cannot create network {self.network}")
        raise PerRunError(f"no free /27 left in {POOL}")

    # --- control API ---------------------------------------------------------------------------------
    def _api(self, method, path, body=None, timeout=15):
        port, token = self.ctl_port, self._token
        if port is None:
            raise PerRunError(f"the fake internet of {self.sid} is not running")
        data = json.dumps(body).encode() if body is not None else None
        conn = http.client.HTTPConnection(CTL_HOST, port, timeout=timeout)
        try:
            conn.request(method, path, body=data, headers={"Authorization": f"Bearer {token}",
                                                           "Content-Type": "application/json"})
            r = conn.getresponse()
            raw = r.read()
        except (OSError, http.client.HTTPException) as e:
            raise PerRunError(f"fakenet control API unreachable at {CTL_HOST}:{port}: {e}") from e
        finally:
            conn.close()
        if r.status != 200:
            raise PerRunError(f"fakenet {method} {path}: HTTP {r.status} {raw[:200]!r}")
        return json.loads(raw)

    def register(self, session_id, ips, web):
        """Attribute traffic from these addresses (all of the session's containers) to the session; serve its web map."""
        self._api("PUT", f"/v1/sessions/{session_id}", {"ips": list(ips), "web": web or {}})

    def update(self, session_id, web):
        self._api("PUT", f"/v1/sessions/{session_id}/web", {"web": web or {}})

    def _records(self, method, path):
        """The records a drain or unregister returns; none before the first start or once closed."""
        if self.ctl_port is None:
            return []
        try:
            return self._api(method, path)["records"]
        except PerRunError:
            if self._closed:  # closed while we asked
                return []
            raise

    def drain(self, session_id):
        """The session's request, TLS and DNS records since the last drain, oldest first."""
        return self._records("POST", f"/v1/sessions/{session_id}/drain")

    def unregister(self, session_id):
        """Forget the session; returns the records it had not drained."""
        return self._records("DELETE", f"/v1/sessions/{session_id}")

    # --- close ---------------------------------------------------------------------------------------
    def _remove(self):
        _docker("rm", "-f", self.container)
        _docker("network", "rm", self.network)

    def close(self):
        """Remove this run's fakenet, then its network (its sandboxes must be gone first). Idempotent, never raises."""
        self._closed = True
        with self._lock:
            self.ctl_port = self._token = None
            try:
                self._remove()
            except Exception:
                pass
