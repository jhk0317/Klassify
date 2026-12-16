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
  build_log, build_seconds, build_exit ({tag: code}), run_stdout, run_exit
  containers      [{"id", "name", "labels": {k: v}}]; networks likewise ([{"name", "labels"}])
  calls_file      path; every argv is appended as one JSON array per line
"""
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
    "containers": [],
    "networks": [],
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
    with open(_state_path(), "w", encoding="utf-8") as f:
        json.dump(st, f)


def _flag(args, name):
    return args[args.index(name) + 1] if name in args and args.index(name) + 1 < len(args) else None


def _label_match(labels, filters):
    for flt in filters:
        k, _, v = flt.partition("=")
        if k not in labels or (v and labels[k] != v):
            return False
    return True


def _filters(args):
    out = []
    for i, a in enumerate(args):
        if a in ("--filter", "-f") and i + 1 < len(args) and args[i + 1].startswith("label="):
            out.append(args[i + 1][len("label="):])
        elif a.startswith("--filter=label="):
            out.append(a[len("--filter=label="):])
    return out


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    st = _load()
    if st.get("calls_file"):
        with open(st["calls_file"], "a", encoding="utf-8") as f:
            f.write(json.dumps(argv) + "\n")
    if st.get("down"):
        sys.stderr.write("Cannot connect to the Docker daemon at unix:///Users/test/.colima/default/docker.sock. Is the docker daemon running?\n")
        return 1
    out = sys.stdout
    cmd = argv[0] if argv else ""
    rest = argv[1:]
    if cmd == "version":
        out.write(json.dumps(st["server"]) + "\n")
        return 0
    if cmd == "info":
        out.write(json.dumps(st["info"]) + "\n")
        return 0
    if cmd == "build":
        tag = _flag(rest, "-t")
        out.write(st["build_log"])
        out.flush()
        time.sleep(float(st["build_seconds"]))
        code = int(st["build_exit"].get(tag, 0))
        if code == 0 and tag:
            st = _load()
            st["images"][tag] = "sha256:" + format(abs(hash(tag)) % (16 ** 12), "012x").ljust(64, "0")
            _save(st)
        return code
    if cmd == "run":
        out.write(st["run_stdout"])
        return int(st["run_exit"])
    if cmd == "image" and rest:
        sub, rest = rest[0], rest[1:]
        if sub == "inspect":
            name = rest[-1] if rest else ""
            if name not in st["images"]:
                sys.stderr.write("Error response from daemon: No such image: %s\n" % name)
                return 1
            out.write(st["images"][name] + "\n")
            return 0
        if sub == "ls":
            for name in sorted(st["images"]):
                out.write(name + "\n")
            return 0
        if sub == "rm":
            for name in [a for a in rest if not a.startswith("-")]:
                st["images"].pop(name, None)
            _save(st)
            return 0
    if cmd == "ps":
        flt = _filters(rest)
        for c in st["containers"]:
            if _label_match(c.get("labels", {}), flt):
                out.write("%s\t%s\n" % (c.get("id", ""), c.get("name", "")))
        return 0
    if cmd == "network" and rest:
        sub, rest = rest[0], rest[1:]
        if sub == "ls":
            flt = _filters(rest)
            for n in st["networks"]:
                if _label_match(n.get("labels", {}), flt):
                    out.write(n["name"] + "\n")
            return 0
        if sub == "rm":
            gone = [a for a in rest if not a.startswith("-")]
            st["networks"] = [n for n in st["networks"] if n["name"] not in gone]
            _save(st)
            return 0
    if cmd == "rm":
        gone = [a for a in rest if not a.startswith("-")]
        st["containers"] = [c for c in st["containers"] if c.get("id") not in gone and c.get("name") not in gone]
        _save(st)
        return 0
    sys.stderr.write("fake docker: unsupported command %r\n" % (argv,))
    return 2


if __name__ == "__main__":
    sys.exit(main())
