#!/usr/bin/env python3
"""Last gate before the public push: scan git objects for plaintext sets, personal
emails, API keys and personal home paths. Reads git objects only, never the working tree.

Full mode scans every blob reachable from any ref plus every commit author and
committer. --tree-only scans HEAD's tree and skips the author check.
"""
import argparse
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import namedtuple

Finding = namedtuple("Finding", "kind where detail")

NOREPLY = "@users.noreply.github.com"
# GitHub commits web-interface merges and pull-request test merges under this address.
GITHUB_WEB = "noreply@github.com"
PUBLIC_EMAILS = "scripts/public_emails.txt"
PUBLIC_COMMITS = "scripts/public_commits.txt"
REQUIRED = ("LICENSE", "LICENSE-DATA", "NOTICE")
LICENSE_FILES = ("LICENSE", "LICENSE-DATA")
ALLOWED_ADDRESSES = ("klassmate@gmail.com", GITHUB_WEB)
ALLOWED_DOMAINS = ("example.com", "example.org", "klass.com", "users.noreply.github.com")

# The last label must be alphabetic, so name@1.2.3 (a model or package version) is not an address.
EMAIL_RE = re.compile(rb"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})")
# A Retina asset name (background@2x.png) is a file, not an address.
ASSET_DOMAIN_RE = re.compile(r"[1-9]x\.(?:png|jpe?g|gif|webp|svg|tiff?|icns|heic)")
# Unix and macOS home directories (also JSON-escaped) and Windows user profiles with one or two backslashes.
# "me" and "test" are placeholders in docs and fakes; "agent" is the sandbox container's own user, not a person.
HOME_NAMES_ALLOWED = (b"me", b"test", b"agent", b"ubuntu")
HOME_RE = re.compile(rb"(?:\\?/(?:Users|home)\\?/|[A-Za-z]:\\{1,2}Users\\{1,2})([A-Za-z0-9._-]+)")
KEY_RES = [re.compile(p.encode()) for p in (
    r"\bsk-or-v1-[A-Za-z0-9]{20,}",
    r"\bsk-ant-[A-Za-z0-9_-]{20,}",
    r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}",
    r"\bAKIA[0-9A-Z]{16}",
    r"\bhf_[A-Za-z0-9]{30,}",
    r"\bgh[pousr]_[A-Za-z0-9]{30,}",
    r"\bgithub_pat_[A-Za-z0-9_]{30,}",
)]


def _git(repo, *args, check=True):
    p = subprocess.run(["git", "-C", repo] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and p.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args), p.stderr.decode(errors="replace").strip()))
    return p.stdout


def _blobs(repo, tree_only):
    """Yield (sha, first path) for each blob."""
    if tree_only:
        for line in _git(repo, "ls-tree", "-r", "-z", "HEAD").split(b"\0"):
            if not line:
                continue
            meta, path = line.split(b"\t", 1)
            _mode, typ, sha = meta.split()
            if typ == b"blob":
                yield sha.decode(), path.decode("utf-8", "replace")
        return
    out = _git(repo, "rev-list", "--objects", "--all")
    seen = set()
    for line in out.decode("utf-8", "replace").splitlines():
        sha, _, path = line.partition(" ")
        if sha not in seen:
            seen.add(sha)
            yield sha, path or "(no path)"


def _read_blobs(repo, items):
    """Yield (sha, path, data or None) via one cat-file --batch; None for non-blobs.

    Raises RuntimeError if git cannot give an object it listed, so a damaged repo never scans clean."""
    proc = subprocess.Popen(["git", "-C", repo, "cat-file", "--batch"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        for sha, path in items:
            proc.stdin.write(sha.encode() + b"\n")
            proc.stdin.flush()
            yield (sha, path) + (_read_object(proc.stdout, sha),)
    finally:
        proc.stdin.close()
        proc.stdout.close()
        proc.wait()


def _read_object(stream, sha):
    """Read one cat-file --batch answer; return the bytes of a blob and None for another type."""
    header = stream.readline().split()
    if len(header) < 3 or header[1] == b"missing":
        raise RuntimeError("git cat-file could not read object %s (%s)" % (sha, b" ".join(header).decode(errors="replace") or "no answer"))
    size = int(header[2])
    data = stream.read(size)
    if len(data) != size or len(stream.read(1)) != 1:
        raise RuntimeError("git cat-file ended early while reading object %s" % sha)
    return data if header[1] == b"blob" else None


def _email_allowed(address, domain, listed=()):
    address, domain = address.lower(), domain.lower()
    return (address in ALLOWED_ADDRESSES or address in listed
            or domain in ALLOWED_DOMAINS or domain.endswith(".example")
            or ASSET_DOMAIN_RE.fullmatch(domain) is not None)


def _listed_emails(repo):
    """Addresses a maintainer listed in scripts/public_emails.txt at HEAD, lowercased.

    Blank lines and # lines are ignored; a missing file is an empty list."""
    raw = _git(repo, "show", "HEAD:" + PUBLIC_EMAILS, check=False).decode("utf-8", "replace")
    lines = (line.strip().lower() for line in raw.splitlines())
    return frozenset(line for line in lines if line and not line.startswith("#"))


def _listed_commits(repo):
    """Full commit hashes listed in scripts/public_commits.txt at HEAD, lowercased: commits whose author and committer
    addresses the owner published, so the addresses are accepted on those commits only and never written out again.

    Blank lines and # comments are ignored; anything but a full 40-hex hash is ignored; a missing file is an empty list."""
    raw = _git(repo, "show", "HEAD:" + PUBLIC_COMMITS, check=False).decode("utf-8", "replace")
    lines = (line.split("#", 1)[0].strip().lower() for line in raw.splitlines())
    return frozenset(line for line in lines if re.fullmatch(r"[0-9a-f]{40}", line))


def _identity_allowed(address, listed):
    address = address.lower()
    return address.endswith(NOREPLY) or address == GITHUB_WEB or address in listed


def set_member_hashes(manifest):
    """sha256 of every packed-set member that must never appear as plaintext (tools_v*.json is exempt)."""
    hashes = set()
    for info in ((manifest or {}).get("packed_sets") or {}).values():
        for member, digest in (info.get("members") or {}).items():
            if not fnmatch.fnmatch(member.rsplit("/", 1)[-1], "tools_v*.json"):
                hashes.add(digest)
    return hashes


def content_variants(data):
    """The bytes as given, LF-normalised and CRLF-normalised, so a line-ending change cannot hide a set file."""
    lf = data.replace(b"\r\n", b"\n")
    return [data, lf, lf.replace(b"\n", b"\r\n")]


def _redact(s):
    return s[:8] + "..." if len(s) > 12 else s


def scan(repo, tree_only=False):
    findings = set()

    def add(kind, where, detail):
        findings.add(Finding(kind, where, detail))

    listed = _listed_emails(repo)
    head_manifest = None
    head_paths = {}
    try:
        for line in _git(repo, "ls-tree", "-r", "-z", "HEAD").split(b"\0"):
            if line:
                meta, path = line.split(b"\t", 1)
                head_paths[path.decode("utf-8", "replace")] = meta.split()[2].decode()
        raw = _git(repo, "show", "HEAD:engine/ENGINE_SOURCE.json", check=False)
        head_manifest = json.loads(raw.decode("utf-8")) if raw else None
    except (RuntimeError, ValueError):
        head_manifest = None

    packed = (head_manifest or {}).get("packed_sets") or {}
    set_hashes = set_member_hashes(head_manifest)

    for name in REQUIRED:
        if name not in head_paths:
            add("missing", name, "absent at HEAD")
    if not packed:
        add("missing", "engine/ENGINE_SOURCE.json", "no packed_sets")

    if not tree_only:
        known = _listed_commits(repo)
        emails = _git(repo, "log", "--all", "--format=%H %ae %ce").decode("utf-8", "replace")
        for line in emails.splitlines():
            commit, *addrs = line.split(" ")
            if commit.lower() in known:
                continue
            for addr in addrs:
                if not _identity_allowed(addr, listed):
                    add("author", commit[:12], addr)

    def scan_text(data, where, with_email, check_email):
        """Key and home-path rules always; the email rule only for text (not binary) data."""
        if with_email and check_email:
            for m in EMAIL_RE.finditer(data):
                addr = m.group(0).decode("utf-8", "replace")
                if not _email_allowed(addr, m.group(1).decode("utf-8", "replace"), listed):
                    add("email", where, addr)
        for rx in KEY_RES:
            for m in rx.finditer(data):
                add("key", where, _redact(m.group(0).decode("latin-1")))
        for m in HOME_RE.finditer(data):
            if m.group(1) not in HOME_NAMES_ALLOWED:
                add("home-path", where, m.group(0).decode("latin-1"))

    for sha, path, data in _read_blobs(repo, _blobs(repo, tree_only)):
        if data is None:
            continue
        if "/bench/seed/" in "/" + path and "_set/" in path:
            add("set-plaintext", path, "set path")
        if any(hashlib.sha256(v).hexdigest() in set_hashes for v in content_variants(data)):
            add("set-plaintext", path, "content matches a packed set member")
        if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
            data = data.decode("utf-16", "replace").encode("utf-8")
            scan_text(data, path, True, path not in LICENSE_FILES)
        else:
            scan_text(data, path, b"\0" not in data, path not in LICENSE_FILES)

    if not tree_only:
        msgs = _git(repo, "log", "--all", "--format=%x01%H%x00%B").decode("utf-8", "replace")
        for chunk in msgs.split("\x01"):
            if chunk:
                commit, _, body = chunk.partition("\x00")
                scan_text(body.encode("utf-8"), "commit:" + commit[:12], True, True)
        fmt = "%(objecttype)%00%(refname)%00%(taggeremail)%00%(contents)%01"
        tags = _git(repo, "for-each-ref", "--format=" + fmt).decode("utf-8", "replace")
        for chunk in tags.split("\x01"):
            fields = chunk.strip("\n").split("\x00", 3)
            if len(fields) == 4 and fields[0] == "tag":
                _typ, ref, tagger, body = fields
                tagger = tagger.strip("<>")
                if not _identity_allowed(tagger, listed):
                    add("author", "tag:" + ref, tagger)
                scan_text(body.encode("utf-8"), "tag:" + ref, True, True)

    for rel, info in packed.items():
        zpath = "engine/" + rel
        if zpath not in head_paths:
            add("missing", zpath, "packed set zip absent at HEAD")
            continue
        blob = _git(repo, "cat-file", "blob", head_paths[zpath])
        if hashlib.sha256(blob).hexdigest() != info.get("sha256"):
            add("missing", zpath, "zip sha256 differs from ENGINE_SOURCE.json")

    return sorted(findings)


def main(argv=None, out=print):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", default=root)
    ap.add_argument("--tree-only", action="store_true")
    args = ap.parse_args(argv)
    try:
        findings = scan(args.repo, tree_only=args.tree_only)
    except RuntimeError as e:
        print("check_public: scan stopped: %s" % e, file=sys.stderr)
        return 2
    if not findings:
        out("clean")
        return 0
    for f in findings:
        out("%s\t%s\t%s" % f)
    out("%d finding(s)" % len(findings))
    return 1


if __name__ == "__main__":
    sys.exit(main())
