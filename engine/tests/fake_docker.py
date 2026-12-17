#!/usr/bin/env python3
"""A fake `docker` for engine tests and the e2e smoke. Answers come from a JSON state file.

Use `install(tmpdir, state)`: it writes state.json and a copy of this script named `docker` (mode 0755)
into tmpdir. The copy finds its state at $FAKE_DOCKER_STATE, else at state.json beside itself.
Run directly (`python3 fake_docker.py <docker args>`), $FAKE_DOCKER_STATE is required.

State keys (all optional; DEFAULTS below):
  down            true -> every command fails like a stopped daemon
  server          the `.Server` object `docker version` prints
  info            the object `docker info` prints
  images          {name: id}; `build` adds, `image rm` removes
  build_log, build_seconds (each a value, or {tag: value} with "" as the fallback), build_exit ({tag: code}, "" too),
  run_stdout, run_stderr, run_exit.  `build` records its --label values into image_meta[tag]["Labels"].
  image_meta      {name: {Created, Size, LsSize, Labels}}; missing fields get defaults. Size is what `image inspect` says
                  (bytes); `image ls` prints LsSize (Docker's human string, "1.4GB"), else Size as "<n>B"
  containers      [{"id", "name", "labels": {k: v}}]; networks likewise ([{"name", "labels"}], id defaults to net-<name>)
  calls_file      path; every argv is appended as one JSON array per line

`-q`/`--quiet` (also inside `-aq`) makes ps, network ls and image ls print IDs only, one per line, no header.
`edit(state_path, fn)` changes the state the way the fake itself does, under its lock (for tests).
"""
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import stat
import sys
import time

PEM_KEY = "-----BEGIN PRIVATE KEY-----\nZmFrZS1wcml2YXRlLWtleS1mb3ItdGVzdHM=\n-----END PRIVATE KEY-----\n"
PEM_CERT = "-----BEGIN CERTIFICATE-----\nZmFrZS1jZXJ0aWZpY2F0ZS1mb3ItdGVzdHM=\n-----END CERTIFICATE-----\n"

DEFAULTS = {
    "down": False,
    "server": {
        "Platform": {"Name": "Docker Engine - Community"}, "Version": "29.2.1", "ApiVersion": "1.53",
        "MinAPIVersion": "1.44", "Os": "linux", "Arch": "arm64", "KernelVersion": "6.8.0-100-generic",
        "GitCommit": "6bc6209", "GoVersion": "go1.25.6",
    },
    "info": {
        "ServerVersion": "29.2.1", "OSType": "linux", "Architecture": "aarch64", "NCPU": 2,
        "MemTotal": 2055491584, "OperatingSystem": "Ubuntu 24.04.3 LTS", "DefaultRuntime": "runc",
    },
    "images": {},
    "build_log": "Step 1/1 : FROM ubuntu:24.04\nSuccessfully built\n",
    "build_seconds": 0,
    "build_exit": {},
    "run_stdout": PEM_KEY + PEM_CERT,
    "run_exit": 0,
    "run_stderr": "",
    "containers": [],
    "networks": [],
    "image_meta": {},
    "calls_file": None,
}


def install(tmpdir, state):
    """Write state.json and an executable `docker` into tmpdir; return the docker path."""
    merged = dict(DEFAULTS)
    merged.update(state or {})
    with open(os.path.join(tmpdir, "state.json"), "w", encoding="utf-8") as f:
        json.dump(merged, f)
    path = os.path.join(tmpdir, "docker")
    shutil.copyfile(os.path.abspath(__file__), path)
    os.chmod(path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    return path


def _state_path():
    return os.environ.get("FAKE_DOCKER_STATE") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")


def _load():
    with open(_state_path(), encoding="utf-8") as f:
        st = json.load(f)
    for k, v in DEFAULTS.items():
        st.setdefault(k, v)
    return st


def _save(st):
    """Atomic: readers see the old or the new file, never a partial one."""
    path = _state_path()
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, path)


@contextlib.contextmanager
def _locked():
    """Serialises read-modify-write across fake invocations (sidecar lock file)."""
    fd = os.open(_state_path() + ".lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def edit(state_path, fn):
    """Load the state at state_path, let fn change it in place, write it back atomically, all under the fake's lock."""
    fd = os.open(state_path + ".lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with open(state_path, encoding="utf-8") as f:
            st = json.load(f)
        fn(st)
        tmp = "%s.%d.edit" % (state_path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(tmp, state_path)
    finally:
        os.close(fd)


def _record_call(path, argv):
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, (json.dumps(argv) + "\n").encode("utf-8"))  # one O_APPEND write per line
    finally:
        os.close(fd)


def _image_id(tag):
    return "sha256:" + hashlib.sha256(tag.encode("utf-8")).hexdigest()


class _BadFormat(Exception):
    pass


def _per_tag(value, tag, default):
    if isinstance(value, dict):
        return value.get(tag, value.get("", default))
    return value


def _labels_of(args):
    out = {}
    for i, a in enumerate(args):
        if a == "--label" and i + 1 < len(args):
            k, _, v = args[i + 1].partition("=")
            out[k] = v
    return out


def _flag(args, *names):
    for n in names:
        if n in args and args.index(n) + 1 < len(args):
            return args[args.index(n) + 1]
    return None


def _filters(args):
    out = []
    for i, a in enumerate(args):
        val = None
        if a in ("--filter", "-f") and i + 1 < len(args) and args[i + 1].startswith("label="):
            val = args[i + 1][len("label="):]
        elif a.startswith("--filter=label="):
            val = a[len("--filter=label="):]
        if val is not None:
            out.append(val)
    return out


def _references(args):
    """Values of --filter reference=<name>."""
    out = []
    for i, a in enumerate(args):
        if a in ("--filter", "-f") and i + 1 < len(args) and args[i + 1].startswith("reference="):
            out.append(args[i + 1][len("reference="):])
        elif a.startswith("--filter=reference="):
            out.append(a[len("--filter=reference="):])
    return out


def _label_match(labels, filters):
    for flt in filters:
        k, _, v = flt.partition("=")
        if k not in labels or (v and labels[k] != v):
            return False
    return True


def _quiet(args):
    """-q, --quiet, or a short-flag cluster holding q (-aq, -qa)."""
    for a in args:
        if a == "--quiet":
            return True
        if len(a) > 1 and a[0] == "-" and a[1] != "-" and a[1:].isalpha() and "q" in a[1:]:
            return True
    return False


def _render(rows, fmt, table_cols, header, quiet=False):
    """rows: list of dicts keyed by the Go-template field names. quiet -> the ID column alone; fmt None -> table
    with header."""
    out = []
    if quiet:
        return [str(r["ID"]) for r in rows]
    if fmt is None:
        out.append("\t".join(header))
        for r in rows:
            out.append("\t".join(str(r[c]) for c in table_cols))
        return out
    for r in rows:
        if fmt.startswith("{{json ") and fmt.endswith("}}"):
            key = fmt[len("{{json "):-2].strip().lstrip(".")
            if key not in r:
                raise _BadFormat(fmt)
            out.append(json.dumps(r[key]))
        elif fmt.startswith("{{.") and fmt.endswith("}}") and fmt.count("{{") == 1:
            key = fmt[3:-2]
            if key not in r:
                raise _BadFormat(fmt)
            out.append(str(r[key]))
        elif fmt == "{{.Repository}}:{{.Tag}}" and "Repository" in r:
            out.append("%s:%s" % (r["Repository"], r["Tag"]))
        else:
            raise _BadFormat(fmt)
    return out


def _net_id(n):
    return n.get("id", "net-" + n["name"])


def _image_rows(st):
    rows = []
    for name, iid in sorted(st["images"].items()):
        meta = st["image_meta"].get(name, {})
        repo, _, tag = name.rpartition(":")
        if not repo:
            repo, tag = name, "latest"
        rows.append({"Repository": repo, "Tag": tag, "Name": name, "Id": iid, "ID": iid,
                     "Created": meta.get("Created", "2026-01-01T00:00:00Z"), "Size": meta.get("Size", 1000000),
                     "Config.Labels": meta.get("Labels") or {}, "Labels": meta.get("Labels") or {}})
    return rows


def _format_of(rest):
    """--format/-f value; -f is a filter when its value starts with label=."""
    for i, a in enumerate(rest):
        if a == "--format" and i + 1 < len(rest):
            return rest[i + 1]
        if a.startswith("--format="):
            return a[len("--format="):]
        if a == "-f" and i + 1 < len(rest) and not rest[i + 1].startswith("label="):
            return rest[i + 1]
    return None


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    st = _load()
    if st.get("calls_file"):
        _record_call(st["calls_file"], argv)
    if st.get("down"):
        sys.stderr.write("Cannot connect to the Docker daemon at unix:///Users/test/.colima/default/docker.sock. Is the docker daemon running?\n")
        return 1
    try:
        return _dispatch(argv, st)
    except _BadFormat as e:
        sys.stderr.write("fake docker: unsupported --format %s for %r\n" % (e, argv))
        return 2


def _dispatch(argv, st):
    out = sys.stdout
    cmd = argv[0] if argv else ""
    rest = argv[1:]
    fmt = _format_of(rest)
    flt = _filters(rest)
    quiet = _quiet(rest)
    if cmd == "version":
        out.write(json.dumps(st["server"]) + "\n")
        return 0
    if cmd == "info":
        out.write(json.dumps(st["info"]) + "\n")
        return 0
    if cmd == "build":
        tag = _flag(rest, "-t")
        out.write(_per_tag(st["build_log"], tag, ""))
        out.flush()
        time.sleep(float(_per_tag(st["build_seconds"], tag, 0)))  # not under the lock
        code = int(_per_tag(st["build_exit"], tag, 0))
        if code == 0 and tag:
            with _locked():
                cur = _load()
                cur["images"][tag] = _image_id(tag)
                cur["image_meta"].setdefault(tag, {})["Labels"] = _labels_of(rest)
                _save(cur)
        return code
    if cmd == "run":
        out.write(st["run_stdout"])
        sys.stderr.write(st["run_stderr"])
        return int(st["run_exit"])
    if cmd == "image" and rest:
        sub, rest = rest[0], rest[1:]
        if sub == "inspect":
            name = [a for a in rest if not a.startswith("-") and a != fmt][-1:] or [""]
            name = name[0]
            rows = [r for r in _image_rows(st) if r["Name"] == name]
            if not rows:
                sys.stderr.write("Error response from daemon: No such image: %s\n" % name)
                return 1
            rows = rows[:1]
            if fmt is None:
                out.write(json.dumps([{k: rows[0][k] for k in ("Id", "Created", "Size")}]) + "\n")
                return 0
            out.write("\n".join(_render(rows, fmt, None, None)) + "\n")
            return 0
        if sub == "ls":
            refs = _references(rest)
            rows = [r for r in _image_rows(st) if _label_match(r["Labels"], flt) and (not refs or r["Name"] in refs)]
            for r in rows:  # ls prints Docker's human size, unlike inspect's byte count
                r["Size"] = st["image_meta"].get(r["Name"], {}).get("LsSize", "%dB" % r["Size"])
            lines = _render(rows, fmt, ("Repository", "Tag", "ID"), ("REPOSITORY", "TAG", "IMAGE ID"), quiet)
            out.write("".join(l + "\n" for l in lines))
            return 0
        if sub == "rm":
            with _locked():
                cur = _load()
                for name in [a for a in rest if not a.startswith("-")]:
                    cur["images"].pop(name, None)
                _save(cur)
            return 0
    if cmd == "ps":
        rows = [{"ID": c.get("id", ""), "Names": c.get("name", "")} for c in st["containers"]
                if _label_match(c.get("labels", {}), flt)]
        out.write("".join(l + "\n" for l in _render(rows, fmt, ("ID", "Names"), ("CONTAINER ID", "NAMES"), quiet)))
        return 0
    if cmd == "network" and rest:
        sub, rest = rest[0], rest[1:]
        if sub == "ls":
            rows = [{"Name": n["name"], "ID": _net_id(n)} for n in st["networks"]
                    if _label_match(n.get("labels", {}), flt)]
            out.write("".join(l + "\n" for l in _render(rows, fmt, ("ID", "Name"), ("NETWORK ID", "NAME"), quiet)))
            return 0
        if sub == "rm":
            gone = [a for a in rest if not a.startswith("-")]
            with _locked():
                cur = _load()
                cur["networks"] = [n for n in cur["networks"] if n["name"] not in gone and _net_id(n) not in gone]
                _save(cur)
            return 0
    if cmd == "rm":
        gone = [a for a in rest if not a.startswith("-")]
        with _locked():
            cur = _load()
            cur["containers"] = [c for c in cur["containers"] if c.get("id") not in gone and c.get("name") not in gone]
            _save(cur)
        return 0
    sys.stderr.write("fake docker: unsupported command %r\n" % (argv,))
    return 2


if __name__ == "__main__":
    sys.exit(main())
