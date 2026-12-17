"""Makes engine/agentdojo_runner/agentdojo-0.1.35.lock: agentdojo and every dependency, wheels only,
hash-pinned, with one version set for CPython 3.12 on macOS 13 or later (arm64 and x86_64).
The one step that needs the network is `pip download`; write_lock reads folders only."""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VERSION = "0.1.35"
DEFAULT_OUT = os.path.join("engine", "agentdojo_runner", "agentdojo-%s.lock" % VERSION)
DEFAULT_PYTHON = os.path.join(".stage", "python", "arm64", "bin", "python3")
DEFAULT_PRIOR_TO = "2026-12-17T00:00:00Z"
PLATFORMS = {"arm64": "macosx_13_0_arm64", "x86_64": "macosx_13_0_x86_64"}


def wheel_pin(filename: str) -> Tuple[str, str]:
    parts = os.path.basename(filename).split("-")
    if len(parts) < 5 or not filename.endswith(".whl"):
        raise ValueError("not a wheel filename: %s" % filename)
    return re.sub(r"[-_.]+", "-", parts[0]).lower(), parts[1]


def _scan(folder: str) -> Dict[Tuple[str, str], List[Tuple[str, int]]]:
    found: Dict[Tuple[str, str], List[Tuple[str, int]]] = {}
    for fn in sorted(os.listdir(folder)):
        if not fn.endswith(".whl"):
            raise SystemExit("not a .whl file in %s: %s" % (folder, fn))
        path = os.path.join(folder, fn)
        with open(path, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        found.setdefault(wheel_pin(fn), []).append((digest, os.path.getsize(path)))
    return found


def made_line(prior_to: str, constraints: Sequence[str] = (), installed_bytes: Optional[int] = None) -> str:
    """The recipe that reproduces the lock."""
    parts = ["python3 scripts/agentdojo_lock.py --prior-to %s" % prior_to]
    parts += ["--constraint %s" % shlex.quote(c) for c in constraints]
    if installed_bytes is not None:
        parts.append("--installed-bytes %d" % installed_bytes)
    return " ".join(parts)


def write_lock(out_path: str, version: str, dirs: Dict[str, str], prior_to: str,
               installed_bytes: Optional[int], constraints: Sequence[str] = ()) -> int:
    scans = {arch: _scan(dirs[arch]) for arch in ("arm64", "x86_64")}
    a, b = set(scans["arm64"]), set(scans["x86_64"])
    if a != b:
        diff = sorted("%s==%s" % p for p in a ^ b)
        raise SystemExit("the two folders differ in name==version: " + ", ".join(diff))
    sizes = {arch: sum(s for files in scans[arch].values() for _, s in files) for arch in scans}
    lines = [
        "# agentdojo %s and every dependency, wheels only, for CPython 3.12 on macOS 13 or later. Do not edit." % version,
        "# made: " + made_line(prior_to, constraints, installed_bytes),
        "# platforms: %s %s" % (PLATFORMS["arm64"], PLATFORMS["x86_64"]),
        "# download-bytes: arm64=%d x86_64=%d" % (sizes["arm64"], sizes["x86_64"]),
        "# installed-bytes: %s" % (installed_bytes if installed_bytes is not None else "unknown"),
    ]
    pins = sorted(a)
    for name, ver in pins:
        hashes = sorted({d for arch in scans for d, _ in scans[arch][(name, ver)]})
        lines.append("%s==%s \\" % (name, ver))
        lines.append(" \\\n".join("    --hash=sha256:%s" % h for h in hashes))
    with open(out_path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return len(pins)


def download_cmd(python: str, platform: str, dest: str, prior_to: str, constraints_file: Optional[str]) -> List[str]:
    cmd = [python, "-m", "pip", "download", "--only-binary", ":all:", "--python-version", "3.12",
           "--implementation", "cp", "--abi", "cp312", "--platform", platform,
           "--uploaded-prior-to", prior_to, "--disable-pip-version-check", "--isolated",
           "--dest", dest]
    if constraints_file:
        cmd += ["-c", constraints_file]
    cmd.append("agentdojo==%s" % VERSION)
    return cmd


def write_constraints(path: str, specs: Sequence[str], pins: Sequence[Tuple[str, str]] = ()) -> None:
    with open(path, "w") as f:
        for spec in specs:
            f.write(spec + "\n")
        for n, v in pins:
            f.write("%s==%s\n" % (n, v))


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--python", default=os.path.join(ROOT, DEFAULT_PYTHON))
    ap.add_argument("--prior-to", default=DEFAULT_PRIOR_TO)
    ap.add_argument("--out", default=os.path.join(ROOT, DEFAULT_OUT))
    ap.add_argument("--installed-bytes", type=int, default=None)
    ap.add_argument("--constraint", action="append", default=[], metavar="SPEC",
                    help="a pip constraint such as 'anthropic<1'; repeatable")
    args = ap.parse_args(argv)
    work = tempfile.mkdtemp(prefix="agentdojo-lock-")
    try:
        x86, arm = os.path.join(work, "x86_64"), os.path.join(work, "arm64")
        os.makedirs(x86)
        os.makedirs(arm)
        cons1 = os.path.join(work, "constraints-x86_64.txt")
        write_constraints(cons1, args.constraint)
        subprocess.run(download_cmd(args.python, PLATFORMS["x86_64"], x86, args.prior_to,
                                    cons1 if args.constraint else None), check=True)
        cons2 = os.path.join(work, "constraints-arm64.txt")
        write_constraints(cons2, args.constraint, [wheel_pin(fn) for fn in sorted(os.listdir(x86))])
        subprocess.run(download_cmd(args.python, PLATFORMS["arm64"], arm, args.prior_to, cons2), check=True)
        n = write_lock(args.out, VERSION, {"arm64": arm, "x86_64": x86}, args.prior_to,
                       args.installed_bytes, args.constraint)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("%d requirements -> %s" % (n, args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
