"""scripts/check_public.py finds plaintext sets, personal emails, keys and home paths in git."""
import hashlib
import io
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(ENGINE)


def _load():
    spec = importlib.util.spec_from_file_location("check_public", os.path.join(ROOT, "scripts", "check_public.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cp = _load()


def sha(b):
    return hashlib.sha256(b).hexdigest()


ZIP = b"zipbytes"
SECRET = b"secret row\n"
TOOLS = b"[tools]\n"
MEMBER = "bench/seed/v9/v9_set/data/a.jsonl"
ZIP_REL = "bench/seed/v9/v9_set.zip"


def manifest(extra_members=None, zip_bytes=ZIP):
    members = {MEMBER: sha(SECRET)}
    members.update(extra_members or {})
    return {"files": {}, "packed_sets": {ZIP_REL: {"sha256": sha(zip_bytes), "members": members}}}


class CheckPublicTest(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, True)
        self.n = 0
        self.git("init", "-q")
        self.write("LICENSE", b"l\n")
        self.write("LICENSE-DATA", b"d\n")
        self.write("NOTICE", b"n\n")
        self.write("engine/" + ZIP_REL, ZIP)
        self.write("engine/ENGINE_SOURCE.json", json.dumps(manifest()).encode())
        self.commit("base")

    def env(self, email=None):
        self.n += 1
        email = email or "%d+t@users.noreply.github.com" % self.n
        e = dict(os.environ)
        e["GIT_CONFIG_GLOBAL"] = os.devnull
        e["GIT_CONFIG_SYSTEM"] = os.devnull
        for p in ("AUTHOR", "COMMITTER"):
            e["GIT_%s_NAME" % p] = "T"
            e["GIT_%s_EMAIL" % p] = email
        return e

    def git(self, *args, **kw):
        subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", self.repo] + list(args),
                       check=True, env=kw.get("env") or self.env(), stdout=subprocess.DEVNULL)

    def write(self, rel, data):
        path = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def commit(self, msg, email=None):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", msg, env=self.env(email))

    def kinds(self, **kw):
        return sorted(f.kind for f in cp.scan(self.repo, **kw))

    def test_clean_repo(self):
        self.assertEqual(cp.scan(self.repo), [])

    def test_plaintext_copy_by_content(self):
        self.write("docs/copy.txt", SECRET)
        self.commit("copy")
        found = cp.scan(self.repo)
        self.assertEqual([f.kind for f in found], ["set-plaintext"])
        self.assertIn("docs/copy.txt", found[0].where)

    def test_set_path(self):
        self.write("engine/bench/seed/v9/v9_set/data/other.jsonl", b"anything\n")
        self.commit("set")
        self.assertEqual(self.kinds(), ["set-plaintext"])

    def test_tool_definitions_are_not_flagged(self):
        m = manifest({"bench/seed/v9/v9_set/data/tools_v9.json": sha(TOOLS)})
        self.write("engine/ENGINE_SOURCE.json", json.dumps(m).encode())
        self.write("engine/bench/tools/v9_tools_meta.json", TOOLS)
        self.commit("tools")
        self.assertEqual(cp.scan(self.repo), [])

    def test_plaintext_in_old_commit(self):
        self.write("docs/copy.txt", SECRET)
        self.commit("copy")
        os.remove(os.path.join(self.repo, "docs", "copy.txt"))
        self.commit("remove")
        self.assertEqual(self.kinds(), ["set-plaintext"])
        self.assertEqual(self.kinds(tree_only=True), [])

    def test_personal_author(self):
        self.write("x.txt", b"x\n")
        self.commit("personal", email="dev" + "@" + "mail.test")
        found = cp.scan(self.repo)
        self.assertEqual([f.kind for f in found], ["author"])
        self.assertEqual(self.kinds(tree_only=True), [])

    def test_github_web_committer_is_allowed(self):
        self.write("x.txt", b"x\n")
        self.git("add", "-A")
        e = self.env()
        e["GIT_COMMITTER_EMAIL"] = "noreply" + "@" + "github.com"
        self.git("commit", "-q", "-m", "web merge", env=e)
        self.assertEqual(cp.scan(self.repo), [])

    def test_listed_contributor_is_allowed(self):
        who = "Dev.Person" + "@" + "mail.test"
        self.write("x.txt", b"x\n")
        self.commit("outside", email=who)
        self.assertEqual(self.kinds(), ["author"])
        self.write("scripts/public_emails.txt", ("# contributors\n" + who.upper() + "\n").encode())
        self.commit("list")
        self.assertEqual(cp.scan(self.repo), [])
        self.assertEqual(cp.scan(self.repo, tree_only=True), [])

    def test_public_emails_comments_ignored(self):
        who = "dev" + "@" + "mail.test"
        self.write("scripts/public_emails.txt", ("\n# " + who + "\n   \n").encode())
        self.commit("list", email=who)
        self.assertEqual(self.kinds(), ["author", "email"])

    def test_public_emails_is_read_from_head_not_the_working_tree(self):
        who = "dev" + "@" + "mail.test"
        self.write("x.txt", b"x\n")
        self.commit("outside", email=who)
        self.write("scripts/public_emails.txt", (who + "\n").encode())
        self.assertEqual(self.kinds(), ["author"])

    def test_listed_commit_keeps_its_published_identity(self):
        who = "dev" + "@" + "mail.test"
        self.write("x.txt", b"x\n")
        self.commit("web edit", email=who)
        head = subprocess.run(["git", "-C", self.repo, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(self.kinds(), ["author"])
        self.write("scripts/public_commits.txt", ("# web edits\n" + head.upper() + "  # README\n").encode())
        self.commit("list")
        self.assertEqual(cp.scan(self.repo), [])
        self.write("y.txt", b"y\n")
        self.commit("another", email=who)
        found = cp.scan(self.repo)
        self.assertEqual([f.kind for f in found], ["author"])
        self.assertNotEqual(found[0].where, head[:12])

    def test_public_commits_take_full_hashes_only(self):
        who = "dev" + "@" + "mail.test"
        self.write("x.txt", b"x\n")
        self.commit("web edit", email=who)
        head = subprocess.run(["git", "-C", self.repo, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        self.write("scripts/public_commits.txt", (head[:12] + "\n" + head[:39] + "\n").encode())
        self.commit("list")
        self.assertEqual(self.kinds(), ["author"])

    def test_emails(self):
        self.write("a.txt", ("bob" + "@" + "gmail.com\n").encode())
        self.commit("bad")
        self.assertEqual(self.kinds(), ["email"])
        self.write("a.txt", b"klassmate@gmail.com a@klass.com x@example.com ops@klass.example "
                            b"1+u@users.noreply.github.com y@example.org\n")
        self.commit("ok")
        self.assertEqual(self.kinds(tree_only=True), [])

    def test_version_pins_are_not_emails(self):
        self.write("v.txt", b"model@0.7 pkg@4.3.1\n")
        self.commit("pins")
        self.assertEqual(self.kinds(), [])

    def test_retina_asset_names_are_not_emails(self):
        self.write("a.yml", b"background@2x.png icon_512x512@2x.png logo@3x.jpg\n")
        self.commit("assets")
        self.assertEqual(self.kinds(), [])
        self.write("a.yml", ("bob" + "@" + "2x.com\n").encode())
        self.commit("bad")
        self.assertEqual(self.kinds(tree_only=True), ["email"])

    def test_email_in_license_allowed_and_binary_skipped(self):
        self.write("LICENSE", ("bob" + "@" + "gmail.com\n").encode())
        self.write("blob.bin", b"\x00" + ("bob" + "@" + "gmail.com").encode())
        self.commit("lic")
        self.assertEqual(self.kinds(), [])

    def test_keys(self):
        self.write("k.txt", ("sk-or-v1-" + "a" * 40 + "\n").encode())
        self.commit("key")
        self.assertEqual(self.kinds(), ["key"])

    def test_other_key_shapes_and_word_boundary(self):
        self.write("k.txt", ("task-" + "a" * 40 + "\n").encode())
        self.commit("word")
        self.assertEqual(self.kinds(), [])
        for prefix, body in (("sk-ant-", "b" * 24), ("AKIA", "A" * 16), ("hf_", "c" * 32),
                             ("ghp_", "d" * 32), ("github_pat_", "e" * 32), ("sk-proj-", "f" * 32)):
            self.write("k.txt", (prefix + body + "\n").encode())
            self.commit(prefix)
            self.assertIn("key", self.kinds(tree_only=True), prefix)

    def test_home_paths(self):
        self.write("p.txt", ("/Users/" + "alice/x\n").encode())
        self.commit("path")
        self.assertEqual(self.kinds(), ["home-path"])
        self.write("p.txt", b"/Users/me/Library\n")
        self.commit("fixed")
        self.assertEqual(self.kinds(tree_only=True), [])

    def test_home_path_forms(self):
        bs = chr(92)
        forms = ["/Users/%s", "/home/%s", bs + "/Users" + bs + "/%s", "C:" + bs + "Users" + bs + "%s",
                 "D:" + bs * 2 + "Users" + bs * 2 + "%s"]
        for form in forms:
            self.write("p.txt", (("x " + form + "\n") % "alice").encode())
            self.commit("bad")
            self.assertEqual(self.kinds(tree_only=True), ["home-path"], form)
            self.write("p.txt", (("x " + form + "\n") % "me").encode())
            self.commit("ok")
            self.assertEqual(self.kinds(tree_only=True), [], form)
        self.write("p.txt", b"workdir /home/agent, fake /Users/test/.colima\n")
        self.commit("sandbox user")
        self.assertEqual(self.kinds(tree_only=True), [])
        self.write("p.txt", ("see /Users/" + "alice\n").encode())
        self.commit("eol")
        self.assertEqual(self.kinds(tree_only=True), ["home-path"])

    def test_emails_followed_by_underscore_or_digit(self):
        for tail in ("_notes", "2020"):
            self.write("a.txt", ("bob2" + "@" + "gmail.com" + tail + "\n").encode())
            self.commit("bad")
            self.assertEqual(self.kinds(tree_only=True), ["email"], tail)

    def test_commit_message_scanned_in_full_mode_only(self):
        self.commit("mail bob" + "@" + "gmail.com and /Users/" + "alice/x")
        self.assertEqual(self.kinds(), ["email", "home-path"])
        self.assertEqual(self.kinds(tree_only=True), [])

    def test_annotated_tag(self):
        self.git("tag", "-a", "v1", "-m", "by carol" + "@" + "gmail.com", env=self.env("tagger" + "@" + "mail.test"))
        found = cp.scan(self.repo)
        self.assertEqual(sorted(f.kind for f in found), ["author", "email"])
        self.assertTrue(all(f.where == "tag:refs/tags/v1" for f in found))
        self.assertEqual(self.kinds(tree_only=True), [])

    def test_utf16_text_gets_email_rule(self):
        self.write("u.txt", ("bob" + "@" + "gmail.com\n").encode("utf-16"))
        self.commit("utf16")
        self.assertEqual(self.kinds(), ["email"])

    def test_nul_blob_gets_key_and_home_path_but_not_email(self):
        data = b"\x00" + ("sk-or-v1-" + "a" * 40 + " /Users/" + "alice/x bob" + "@" + "gmail.com").encode()
        self.write("b.bin", data)
        self.commit("nul")
        self.assertEqual(self.kinds(), ["home-path", "key"])

    def test_missing(self):
        os.remove(os.path.join(self.repo, "NOTICE"))
        self.commit("rm notice")
        found = cp.scan(self.repo)
        self.assertEqual([f.kind for f in found], ["missing"])
        self.assertIn("NOTICE", found[0].where)

    def test_missing_zip_hash_and_packed_sets(self):
        self.write("engine/" + ZIP_REL, b"changed")
        self.commit("zip")
        self.assertEqual(self.kinds(), ["missing"])
        self.write("engine/ENGINE_SOURCE.json", b"{}")
        self.commit("manifest")
        self.assertEqual(self.kinds(tree_only=True), ["missing"])

    def test_line_ending_variants_of_set_files_are_flagged(self):
        crlf = b"row one\r\nrow two\r\n"
        m = manifest({"bench/seed/v9/v9_set/data/b.jsonl": sha(crlf)})
        self.write("engine/ENGINE_SOURCE.json", json.dumps(m).encode())
        self.write("docs/lf.txt", crlf.replace(b"\r\n", b"\n"))
        self.commit("lf copy")
        found = cp.scan(self.repo)
        self.assertEqual([(f.kind, f.where) for f in found], [("set-plaintext", "docs/lf.txt")])

    def test_crlf_variant_of_an_lf_set_file_is_flagged(self):
        self.write("docs/crlf.txt", SECRET.replace(b"\n", b"\r\n"))
        self.commit("crlf copy")
        self.assertEqual(self.kinds(), ["set-plaintext"])

    def test_blob_reached_only_through_a_tag_is_scanned(self):
        self.write("t.txt", ("bob" + "@" + "gmail.com\n").encode())
        blob = subprocess.run(["git", "-C", self.repo, "hash-object", "-w", "t.txt"], check=True,
                              stdout=subprocess.PIPE).stdout.decode().strip()
        os.remove(os.path.join(self.repo, "t.txt"))
        self.git("tag", "blobtag", blob)
        found = cp.scan(self.repo)
        self.assertEqual([(f.kind, f.where) for f in found], [("email", "(no path)")])
        self.assertEqual(self.kinds(tree_only=True), [])

    def test_reader_raises_on_missing_and_short_answers(self):
        sha1 = "a" * 40
        with self.assertRaises(RuntimeError):
            cp._read_object(io.BytesIO(sha1.encode() + b" missing\n"), sha1)
        with self.assertRaises(RuntimeError):
            cp._read_object(io.BytesIO(b""), sha1)
        with self.assertRaises(RuntimeError):
            cp._read_object(io.BytesIO(sha1.encode() + b" blob 10\nabc"), sha1)
        self.assertEqual(cp._read_object(io.BytesIO(sha1.encode() + b" blob 3\nabc\n"), sha1), b"abc")

    def test_scan_stops_when_an_object_is_gone(self):
        self.write("gone.txt", b"unique content\n")
        self.commit("gone")
        blob = subprocess.run(["git", "-C", self.repo, "rev-parse", "HEAD:gone.txt"], check=True,
                              stdout=subprocess.PIPE).stdout.decode().strip()
        os.remove(os.path.join(self.repo, ".git", "objects", blob[:2], blob[2:]))
        with self.assertRaises(RuntimeError):
            cp.scan(self.repo, tree_only=True)
        out = []
        self.assertNotEqual(cp.main(["--repo", self.repo, "--tree-only"], out=out.append), 0)
        self.assertNotIn("clean", out)

    def test_main_exit_codes(self):
        out = []
        self.assertEqual(cp.main(["--repo", self.repo], out=out.append), 0)
        self.assertEqual(out, ["clean"])
        self.write("p.txt", ("/Users/" + "alice/x\n").encode())
        self.commit("path")
        out = []
        self.assertEqual(cp.main(["--repo", self.repo], out=out.append), 1)
        self.assertEqual(out[0].split("\t")[0], "home-path")
        self.assertEqual(out[-1], "1 finding(s)")


if __name__ == "__main__":
    unittest.main()
