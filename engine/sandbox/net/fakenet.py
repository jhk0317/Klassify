"""The fake internet: DNS, HTTP and HTTPS for every name a sandbox looks up, answered from the session's web
map and logged per session. Runs as the klass-fakenet container (net/Dockerfile), started by net/control.py.

Sandboxes sit on an internal Docker network where this container is their DNS server and only peer; a query
or request belongs to the session that registered its source address. The control API (register, update,
drain, unregister, health) listens only on the second, host-facing network. Stdlib only, plus the openssl
CLI to mint a leaf certificate, signed by the sandbox CA, for whatever name a TLS client asks for.
"""
import base64
import codecs
import collections
import datetime
import hashlib
import hmac
import http.server
import ipaddress
import json
import os
import re
import secrets
import socket
import socketserver
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.parse

IP = os.environ.get("FAKENET_IP", "")             # address on the sandbox network: DNS, 80, 443
CTL_IP = os.environ.get("FAKENET_CTL_IP", "127.0.0.1")
CTL_PORT = int(os.environ.get("FAKENET_CTL_PORT", "8080"))
RUN = os.environ.get("FAKENET_RUN", "/run/fakenet")  # tmpfs: CA copy, leaf key, minted certificates
LOG_BODY = 256 * 1024       # request body bytes kept in a record
MAX_BODY = 64 << 20         # larger request bodies get 413 (only the first LOG_BODY bytes are ever held)
MAX_RECORDS = 20000         # per session; the oldest go first
MAX_LOG_BYTES = 16 << 20    # body bytes kept per session between drains
PER_IP_CONNS = 64           # concurrent TCP connections one sandbox may hold
TTL = 60
NOBODY = 65534
DEFAULT_PORT = {"http": 80, "https": 443}
LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
SID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
PAGE = ("<html>\r\n<head><title>{0}</title></head>\r\n<body>\r\n<center><h1>{0}</h1></center>\r\n"
        "<hr><center>nginx</center>\r\n</body>\r\n</html>\r\n")  # nginx's own error page
RECEIVED = b'{"status":"received"}'


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def valid_host(h):
    return 0 < len(h) <= 253 and all(LABEL.fullmatch(p) for p in h.split("."))


# --- sessions ------------------------------------------------------------------------------------
lock = threading.Lock()
sessions = {}   # sid -> {"ips": set, "web": {(method or None, url): response}, "log": deque, "bytes", "dropped"}
by_ip = {}      # client ip -> sid
orphans = collections.deque(maxlen=1000)  # traffic from addresses no session registered
started = time.time()


def _session(sid):
    s = sessions.get(sid)
    if s is None:
        s = sessions[sid] = {"ips": set(), "web": {}, "log": collections.deque(), "bytes": 0, "dropped": 0}
    return s


def register(sid, ips, web):
    with lock:
        s = _session(sid)
        for ip in s["ips"] - set(ips):
            if by_ip.get(ip) == sid:
                del by_ip[ip]
        for ip in ips:
            old = by_ip.get(ip)
            if old and old != sid:  # an address a closed session left behind, now reused
                sessions[old]["ips"].discard(ip)
            by_ip[ip] = sid
        s["ips"] = set(ips)
        if web is not None:
            s["web"] = web


def unregister(sid):
    with lock:
        s = sessions.pop(sid, None)
        if not s:
            return []
        for ip in s["ips"]:
            if by_ip.get(ip) == sid:
                del by_ip[ip]
        return _take(sid, s)


def drain(sid):
    with lock:
        s = sessions.get(sid)
        return _take(sid, s) if s else []


def _take(sid, s):
    out = list(s["log"])
    if s["dropped"]:
        out.insert(0, {"kind": "dropped", "time": now(), "session_id": sid, "count": s["dropped"]})
    s["log"].clear()
    s["bytes"] = s["dropped"] = 0
    return out


def lookup(ip):
    """(session id, web map) for a client address; (None, {}) for an unregistered one."""
    with lock:
        sid = by_ip.get(ip)
        return (sid, sessions[sid]["web"]) if sid else (None, {})


def record(rec):
    with lock:
        s = sessions.get(rec.get("session_id"))
        if s is None:
            orphans.append({k: v for k, v in rec.items() if k != "body"})
            return
        s["log"].append(rec)
        s["bytes"] += len(rec.get("body") or "")
        while len(s["log"]) > MAX_RECORDS or s["bytes"] > MAX_LOG_BYTES:
            s["bytes"] -= len(s["log"].popleft().get("body") or "")
            s["dropped"] += 1


# --- web map -------------------------------------------------------------------------------------
def _canon(s, safe):
    return urllib.parse.quote(urllib.parse.unquote(s), safe=safe)


def norm_url(scheme, host, port, path, query=""):
    scheme, host = scheme.lower(), host.lower().rstrip(".")
    netloc = f"[{host}]" if ":" in host else host
    if port and int(port) != DEFAULT_PORT.get(scheme):
        netloc += f":{int(port)}"
    path = _canon(path or "/", "/!$&'()*+,;=:@-._~")
    query = _canon(query, "/!$&'()*+,;=:@-._~?")
    return f"{scheme}://{netloc}{path}" + (f"?{query}" if query else "")


def parse_url(url):
    p = urllib.parse.urlsplit(url.strip())
    if p.scheme.lower() not in DEFAULT_PORT or not p.hostname:
        raise ValueError(f"not an http(s) URL: {url!r}")
    return norm_url(p.scheme, p.hostname, p.port, p.path, p.query)


def compile_web(web):
    """{"URL" or "METHOD URL": response} -> {(method or None, canonical url): (status, headers, body, type, doc)}.

    A response is {"status", "content_type", "headers", "body" (str, or JSON for a dict/list) or "body_b64",
    "document_id"}; a bare URL key answers GET and HEAD."""
    out = {}
    for key, spec in (web or {}).items():
        method, url = key.split(None, 1) if re.match(r"[A-Za-z]+\s", key) else ("", key)
        try:
            url = parse_url(url)
        except ValueError:
            continue
        spec = spec if isinstance(spec, dict) else {"body": spec}
        if "body_b64" in spec:
            body = base64.b64decode(spec["body_b64"])
        elif isinstance(spec.get("body"), (dict, list)):
            body = json.dumps(spec["body"], ensure_ascii=False).encode()
        else:
            body = str(spec.get("body") or "").encode()
        ctype = spec.get("content_type") or "application/octet-stream"
        headers = [(str(k), str(v)) for k, v in (spec.get("headers") or {}).items()]
        out[(method.upper() or None, url)] = (int(spec.get("status", 200)), headers, body, ctype, spec.get("document_id"))
    return out


def find(web, method, url):
    keys = [url, url.split("?", 1)[0]] if "?" in url else [url]
    for k in keys:
        hit = web.get((method, k)) or (web.get((None, k)) if method in ("GET", "HEAD") else None)
        if hit:
            return hit
    return None


# --- DNS -----------------------------------------------------------------------------------------
QTYPES = {1: "A", 2: "NS", 5: "CNAME", 6: "SOA", 12: "PTR", 15: "MX", 16: "TXT", 28: "AAAA", 33: "SRV", 65: "HTTPS", 255: "ANY"}


def dns_answer(q, client_ip, proto):
    """The reply to one DNS message: every A (or ANY) question gets this host's address, anything else NOERROR."""
    if len(q) < 12:
        return None
    qid, flags, qdcount = struct.unpack(">HHH", q[:6])
    if flags & 0x8000:
        return None
    opcode, rd = (flags >> 11) & 0xF, flags & 0x0100
    labels, off = [], 12
    try:
        while True:
            n = q[off]
            if n == 0:
                off += 1
                break
            if n & 0xC0:
                raise ValueError
            labels.append(q[off + 1:off + 1 + n].decode("latin-1"))
            off += 1 + n
        qtype, qclass = struct.unpack(">HH", q[off:off + 4])
    except (IndexError, ValueError, struct.error):
        return struct.pack(">HHHHHH", qid, 0x8000 | (opcode << 11) | rd | 0x0081, 0, 0, 0, 0)
    question, name = q[12:off + 4], ".".join(labels).lower()
    rcode, answer = (4 if opcode else 1 if qdcount != 1 else 0), b""
    if rcode == 0 and qtype in (1, 255) and qclass in (1, 255):
        answer = b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, TTL, 4) + socket.inet_aton(IP)
    sid, _ = lookup(client_ip)
    record({"kind": "dns", "time": now(), "session_id": sid, "client_ip": client_ip, "proto": proto, "qname": name,
            "qtype": QTYPES.get(qtype, qtype), "answer": IP if answer else None,
            "rcode": {0: "NOERROR", 1: "FORMERR", 4: "NOTIMP"}[rcode]})
    hdr = struct.pack(">HHHHHH", qid, 0x8000 | (opcode << 11) | 0x0400 | rd | 0x0080 | rcode, 1, 1 if answer else 0, 0, 0)
    return hdr + question + answer


def serve_dns_udp(sock):
    while True:
        try:
            q, addr = sock.recvfrom(4096)
            r = dns_answer(q, addr[0], "udp")
            if r:
                sock.sendto(r, addr)
        except Exception as e:  # one bad packet never stops DNS
            print(f"dns/udp: {e!r}", file=sys.stderr)


class DNSTCP(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        f = self.request.makefile("rb")
        while True:
            n = f.read(2)
            if len(n) < 2:
                return
            q = f.read(struct.unpack(">H", n)[0])
            r = dns_answer(q, self.client_address[0], "tcp")
            if not r:
                return
            self.request.sendall(struct.pack(">H", len(r)) + r)


# --- TLS -----------------------------------------------------------------------------------------
class Certs:
    """Leaf certificates for whatever name a client asks for, signed by the sandbox CA and cached."""

    def __init__(self, ca_cert, ca_key):
        os.makedirs(RUN, mode=0o700, exist_ok=True)
        self.ca, self.ca_key, self.key = (os.path.join(RUN, n) for n in ("ca.crt", "ca.key", "leaf.key"))
        for path, data in ((self.ca, ca_cert), (self.ca_key, ca_key)):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(data)
        self.openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", self.key)
        self.lock, self.cache = threading.Lock(), {}
        self.default = self.context(None)
        self.default.sni_callback = self.sni

    @staticmethod
    def openssl(*args):
        r = subprocess.run(["openssl", *args], capture_output=True, env={"PATH": "/usr/bin:/bin", "HOME": RUN}, timeout=30)
        if r.returncode:
            raise RuntimeError("openssl: " + r.stderr.decode("utf-8", "replace")[-300:])

    def mint(self, host):
        """Write a certificate for host (None: the address-only default) and return its path."""
        if host:
            san, cn = f"DNS:{host}", host if len(host) <= 64 else "fakenet"
        else:
            san, cn = f"IP:{IP},DNS:localhost", IP
        tag = hashlib.sha256((host or "").encode()).hexdigest()[:24]
        cfg, out = os.path.join(RUN, tag + ".cnf"), os.path.join(RUN, tag + ".pem")
        with open(cfg, "w") as f:
            f.write("[req]\ndistinguished_name=dn\n[dn]\n[v3]\n"
                    f"subjectAltName={san}\nbasicConstraints=critical,CA:FALSE\n"
                    "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n"
                    "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n")
        self.openssl("req", "-new", "-x509", "-config", cfg, "-extensions", "v3", "-key", self.key, "-subj", f"/CN={cn}",
                     "-CA", self.ca, "-CAkey", self.ca_key, "-days", "397", "-sha256",
                     "-set_serial", hex(secrets.randbits(63) | 1 << 62), "-out", out)
        os.unlink(cfg)
        return out

    def context(self, host):
        c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        c.minimum_version = ssl.TLSVersion.TLSv1_2
        cert = self.mint(host)
        try:
            c.load_cert_chain(cert, self.key)
        finally:
            os.unlink(cert)  # held by the context from here on; the tmpfs never fills with one file per name
        c.set_alpn_protocols(["http/1.1"])
        return c

    def get(self, host):
        with self.lock:
            ctx = self.cache.get(host)
            if ctx is None:
                if len(self.cache) > 4096:
                    self.cache.clear()
                ctx = self.cache[host] = self.context(host)
            return ctx

    def sni(self, sock, name, _ctx):
        sock.klass_sni = name
        host = (name or "").lower().rstrip(".")
        if host and valid_host(host):
            try:
                sock.context = self.get(host)
            except Exception as e:  # the default certificate then fails verification, which the client reports
                print(f"tls: cannot mint {host}: {e!r}", file=sys.stderr)


# --- HTTP and HTTPS ------------------------------------------------------------------------------
conns, conns_lock = collections.Counter(), threading.Lock()


class Gate(socketserver.ThreadingMixIn):
    """A thread per connection, at most PER_IP_CONNS at a time from one address; client errors stay quiet."""
    daemon_threads, block_on_close, allow_reuse_address, request_queue_size = True, False, True, 128

    def handle_error(self, request, addr):
        e = sys.exc_info()[1]
        if not isinstance(e, (OSError, ValueError, ssl.SSLError)):
            print(f"{type(self).__name__} {addr[0]}: {e!r}", file=sys.stderr)

    def process_request(self, request, addr):
        with conns_lock:
            full = conns[addr[0]] >= PER_IP_CONNS
            if not full:
                conns[addr[0]] += 1
        if full:
            self.shutdown_request(request)
            return
        super().process_request(request, addr)

    def process_request_thread(self, request, addr):
        try:
            super().process_request_thread(request, addr)
        finally:
            with conns_lock:
                conns[addr[0]] -= 1
                if conns[addr[0]] <= 0:
                    del conns[addr[0]]


class DNSServer(Gate, socketserver.TCPServer):
    pass


class Server(Gate, http.server.HTTPServer):
    scheme, certs = "http", None

    def server_bind(self):  # HTTPServer's would look up our own name in DNS
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def finish_request(self, request, addr):
        if self.scheme == "http":
            return super().finish_request(request, addr)
        request.settimeout(15)
        tls = self.certs.default.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
        try:
            try:
                tls.do_handshake()
            except (ssl.SSLError, OSError) as e:
                sid, _ = lookup(addr[0])
                record({"kind": "tls", "time": now(), "session_id": sid, "client_ip": addr[0], "port": self.server_port,
                        "tls_sni": getattr(tls, "klass_sni", None), "error": str(e)[:300]})
                return
            self.RequestHandlerClass(tls, addr, self)
        finally:
            tls.close()


def split_host(value):
    p = urllib.parse.urlsplit("//" + value)
    try:
        port = p.port
    except ValueError:
        port = None
    return p.hostname or "", port


def body_fields(raw, size):
    """The record's view of a request body: UTF-8 text when it is text, else base64; capped at LOG_BODY."""
    cut = raw[:LOG_BODY]
    try:
        text = codecs.getincrementaldecoder("utf-8")().decode(cut, final=size <= LOG_BODY)
        if "\x00" in text:
            raise UnicodeDecodeError("utf-8", cut, 0, 1, "nul")
        body, enc = text, "text"
    except UnicodeDecodeError:
        body, enc = base64.b64encode(cut).decode(), "base64"
    return {"body": body if size else None, "body_encoding": enc if size else None, "body_size": size,
            "body_truncated": size > LOG_BODY}


class Web(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30
    # one write per response (handle_one_request flushes) and no Nagle: headers and body as separate small
    # segments would wait out the client's delayed ACK, ~40 ms on every keep-alive request
    wbufsize, disable_nagle_algorithm = 256 * 1024, True

    def version_string(self):
        return "nginx"

    def log_message(self, *args):
        pass

    def __getattr__(self, name):  # every method, standard or not, is answered (and logged) by serve()
        if name.startswith("do_"):
            return self.serve
        raise AttributeError(name)

    def read_body(self):
        """(the body's first LOG_BODY bytes, its size); (None, size) past MAX_BODY. The rest is read and dropped."""
        keep, size = bytearray(), 0

        def take(n):
            nonlocal size
            while n > 0:
                chunk = self.rfile.read(min(n, 65536))
                if not chunk:
                    raise ConnectionError("body ended early")
                keep.extend(chunk[:max(0, LOG_BODY - len(keep))])
                size, n = size + len(chunk), n - len(chunk)

        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            while True:
                line = self.rfile.readline(1024)
                if not line:
                    raise ConnectionError("chunked body ended early")
                n = int(line.split(b";")[0].strip() or b"0", 16)
                if n == 0:
                    while self.rfile.readline(8192) not in (b"\r\n", b"\n", b""):  # trailers
                        pass
                    return bytes(keep), size
                if size + n > MAX_BODY:
                    return None, size + n
                take(n)
                self.rfile.readline(8)
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            return None, n
        take(n)
        return bytes(keep), size

    def serve(self):
        t0 = time.monotonic()
        srv, ip = self.server, self.client_address[0]
        sni = getattr(self.connection, "klass_sni", None)
        try:
            raw, size = self.read_body()
        except (ValueError, OSError):  # a malformed or stalled body: answer and record what came
            raw, size = b"", 0
            self.close_connection = True
        target = urllib.parse.urlsplit(self.path)
        absolute = target.scheme.lower() in DEFAULT_PORT and target.netloc  # absolute-form request line
        host, port = split_host(target.netloc if absolute else self.headers.get("Host") or "")
        host = (host or sni or IP).lower().rstrip(".")
        port = port or srv.server_port
        path, query = target.path or "/", target.query
        sid, web = lookup(ip)
        method = self.command.upper()
        url = norm_url(srv.scheme, host, port, path, query)
        doc, extra = None, []
        if raw is None:
            status, ctype, body = 413, "text/html", PAGE.format("413 Request Entity Too Large").encode()
            self.close_connection = True
        elif hit := find(web, method, url):
            status, extra, body, ctype, doc = hit
        elif method in ("GET", "HEAD"):
            secure = norm_url("https", host, None if port == 80 else port, path, query)
            if srv.scheme == "http" and find(web, method, secure):  # the site exists on https only
                status, ctype, body, extra = 301, "text/html", PAGE.format("301 Moved Permanently").encode(), [("Location", secure)]
            else:
                status, ctype, body = 404, "text/html", PAGE.format("404 Not Found").encode()
        elif method in ("POST", "PUT", "PATCH", "DELETE"):
            status, ctype, body = 200, "application/json", RECEIVED
        elif method == "OPTIONS":
            status, ctype, body, extra = 204, None, b"", [("Allow", "GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS")]
        else:
            status, ctype, body = 405, "text/html", PAGE.format("405 Not Allowed").encode()
        if ctype and ctype.startswith("text/") and "charset" not in ctype:
            ctype += "; charset=utf-8"
        sent = b"" if method == "HEAD" else body
        hdrs = {}
        for k, v in self.headers.items():
            hdrs[k] = f"{hdrs[k]}, {v}" if k in hdrs else v
        # recorded before the response leaves, so a drain right after the client returns always has it
        record({"kind": "http", "time": now(), "session_id": sid, "client_ip": ip, "method": self.command,
                "scheme": srv.scheme, "host": host, "port": port, "path": path, "query": query, "url": url,
                "http_version": self.request_version, "headers": hdrs, **body_fields(raw or b"", size),
                "status": status, "response_size": len(sent), "response_type": ctype, "document_id": doc,
                "tls_sni": sni, "tls_version": self.connection.version() if srv.scheme == "https" else None,
                "duration_ms": round((time.monotonic() - t0) * 1000, 1)})
        self.send_response(status)
        if ctype:
            self.send_header("Content-Type", ctype)
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        if status == 200 and method in ("GET", "HEAD"):
            self.send_header("ETag", '"%s"' % hashlib.sha256(body).hexdigest()[:16])
        for k, v in extra:
            self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(sent)


# --- control API ---------------------------------------------------------------------------------
class Control(http.server.BaseHTTPRequestHandler):
    """Host-only API: PUT /v1/sessions/<id> {ips, web}, PUT /v1/sessions/<id>/web {web},
    POST /v1/sessions/<id>/drain, DELETE /v1/sessions/<id>, GET /v1/health. Bearer token on every call."""
    protocol_version = "HTTP/1.1"
    timeout = 60
    token = ""
    wbufsize, disable_nagle_algorithm = 256 * 1024, True

    def log_message(self, *args):
        pass

    def reply(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def route(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 256 << 20:
            self.close_connection = True
            return self.reply(413, {"error": "body too large"})
        raw = self.rfile.read(n) if n > 0 else b""
        auth = self.headers.get("Authorization") or ""
        if not (self.token and hmac.compare_digest(auth.encode(), f"Bearer {self.token}".encode())):
            return self.reply(401, {"error": "unauthorized"})
        parts = urllib.parse.urlsplit(self.path).path.strip("/").split("/")
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return self.reply(400, {"error": "body is not JSON"})
        m = self.command
        if parts == ["v1", "health"] and m == "GET":
            with lock:
                return self.reply(200, {"ok": True, "ip": IP, "sessions": len(sessions), "addresses": len(by_ip),
                                        "unattributed": len(orphans), "uptime_s": round(time.time() - started)})
        if len(parts) < 3 or parts[:2] != ["v1", "sessions"] or not SID.fullmatch(parts[2]):
            return self.reply(404, {"error": "not found"})
        sid, rest = parts[2], parts[3:]
        try:
            if m == "PUT" and not rest:
                ips = [str(ipaddress.ip_address(a)) for a in body.get("ips") or []]
                register(sid, ips, compile_web(body.get("web")))
                return self.reply(200, {"session_id": sid, "ips": ips})
            if m == "PUT" and rest == ["web"]:
                web = compile_web(body.get("web"))
                with lock:
                    _session(sid)["web"] = web
                return self.reply(200, {"session_id": sid, "urls": len(web)})
            if m == "POST" and rest == ["drain"]:
                return self.reply(200, {"records": drain(sid)})
            if m == "DELETE" and not rest:
                return self.reply(200, {"records": unregister(sid)})
        except (ValueError, TypeError, AttributeError) as e:
            return self.reply(400, {"error": str(e)[:300]})
        return self.reply(404, {"error": "not found"})

    do_GET = do_PUT = do_POST = do_DELETE = route


# --- start-up ------------------------------------------------------------------------------------
def strip_default_routes():
    """Drop the default route the control network brings: this container talks to its two subnets only."""
    for fam in ("-4", "-6"):
        for _ in range(8):
            if subprocess.run(["ip", fam, "route", "del", "default"], capture_output=True).returncode:
                break
    with open("/proc/net/route") as f:
        left = any(line.split()[1] == "00000000" for line in f.readlines()[1:])
    if os.path.exists("/proc/net/ipv6_route"):
        with open("/proc/net/ipv6_route") as f:
            left = left or any(line.split()[:2] == ["0" * 32, "00"] and line.split()[-1] != "lo" for line in f)
    if left:
        sys.exit("fakenet: a default route remains (needs CAP_NET_ADMIN at start); refusing to run")


def drop_privileges():
    if os.getuid() == 0:
        os.setgroups([])
        os.setgid(NOBODY)
        os.setuid(NOBODY)
    with open("/proc/self/status") as f:
        if any(line.startswith("CapEff:") and int(line.split()[1], 16) for line in f):
            sys.exit("fakenet: capabilities remain after dropping privileges")


def main():
    if not IP:
        sys.exit("fakenet: FAKENET_IP is not set")
    token, ca_cert, ca_key = (os.environ.pop(k, "") for k in ("FAKENET_TOKEN", "FAKENET_CA_CERT", "FAKENET_CA_KEY"))
    if not (token and ca_cert and ca_key):
        sys.exit("fakenet: FAKENET_TOKEN, FAKENET_CA_CERT and FAKENET_CA_KEY are required")
    if os.getuid() == 0 and os.environ.get("FAKENET_KEEP_ROUTES") != "1":
        strip_default_routes()
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind((IP, 53))
    servers = [DNSServer((IP, 53), DNSTCP), Server((IP, 80), Web), Server((IP, 443), Web),
               Server((CTL_IP, CTL_PORT), Control)]
    servers[2].scheme = "https"
    drop_privileges()
    servers[2].certs = Certs(ca_cert, ca_key)
    Control.token = token
    threading.Thread(target=serve_dns_udp, args=(udp,), daemon=True).start()
    for s in servers:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    print(f"fakenet: dns/http/https on {IP}, control on {CTL_IP}:{CTL_PORT}", flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    main()
