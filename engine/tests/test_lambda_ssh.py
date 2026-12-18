"""ssh, the remote helper, the tunnel and the fake ssh (phase 4, Task 5).

Nothing here reaches a network, a real ssh, a real Docker or an instance: ssh is tests/fake_ssh.py, and the bash helper
runs locally with shim docker/sudo/grep/curl commands on PATH that record their argv. Key and token strings are built
at run time so the repository history never holds a key-looking literal.
"""
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from klass_app import lambda_ssh
from klass_app.hf_check import DOWNLOAD_EXCLUDE
from tests import fake_hf_cli, fake_ssh

HF_TOKEN = "fake-hf-token-" + "0001"
VLLM_KEY = "fake-vllm-key-" + "0001"
LAMBDA_KEY = "fake-lambda-key-" + "0001"
DIGEST = "sha256:20fdb089454afbb324efa4110a2c025ff7b27cc1a086e07aa580b18df8ad1ce1"
IMAGE = "vllm/vllm-openai@" + DIGEST
REPO = "Qwen/Qwen2.5-1.5B-Instruct"
SHA = "989aa79" + "0" * 33
IP = "203.0.113.10"
SCRIPT = lambda_ssh.REMOTE_SCRIPT
BASH_PATH = "/usr/bin:/bin"
# the Qwen2.5-like repository with files the download must leave out
QWEN_AND_BIN = fake_hf_cli.QWEN_FILES + ("pytorch_model.bin", "original/consolidated.00.pth", "original/params.json")

_RECORD_SHIM = """#!%(python)s
import json, os, sys
with open(%(calls)r, "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
%(tail)s
"""


def _write_shim(directory, name, calls, tail=""):
    path = os.path.join(directory, name)
    with open(path, "w") as f:
        f.write(_RECORD_SHIM % {"python": sys.executable, "calls": calls, "tail": tail})
    os.chmod(path, stat.S_IRWXU)
    return path


def _token_holders(token):
    """Off macOS the helper's token check reads every other process's environment (/proc/<pid>/environ) and fails closed
    on one it cannot read: when a download test sees token_left, this names those processes in the failure message."""
    found = []
    for name in os.listdir("/proc") if os.path.isdir("/proc") else []:
        if not name.isdigit():
            continue
        path = "/proc/%s/environ" % name
        if not os.access(path, os.R_OK):
            continue
        try:
            with open(path, "rb") as f:
                hit = token.encode() in f.read()
            with open("/proc/%s/cmdline" % name, "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode("utf-8", "replace")[:120]
        except OSError as e:
            if os.path.exists(path):
                found.append((name, "unreadable: %s" % e.__class__.__name__))
            continue
        if hit:
            found.append((name, "holds the token: " + cmd))
    return found


def _calls(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def _get(url, headers=None):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers=headers or {})
    with opener.open(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


class SshTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = os.path.realpath(self._tmp.name)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.ssh_calls = os.path.join(self.tmp, "ssh-calls.jsonl")
        self.ssh = fake_ssh.install(self.bin, {"calls_file": self.ssh_calls})
        self.state = os.path.join(self.bin, fake_ssh.STATE_NAME)
        patcher = mock.patch.dict(os.environ, {"KLASS_SSH": self.ssh})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.data = os.path.join(self.tmp, "data")
        os.makedirs(self.data)
        # a space in the path, like ~/Library/Application Support on a Mac
        self.known_hosts = os.path.join(self.tmp, "Application Support", "known_hosts")
        lambda_ssh.write_known_hosts(self.known_hosts, IP, "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIfake klassify-host")
        self.key_path = os.path.join(self.tmp, "id")

    def remote(self, secrets=()):
        return lambda_ssh.Remote(IP, self.key_path, self.known_hosts, lambda: list(secrets))

    def ssh_records(self):
        return _calls(self.ssh_calls)


class InstallIdAndKeysTest(SshTestBase):
    def test_install_id_is_stable_and_eight_hex(self):
        a = lambda_ssh.install_id(self.data)
        self.assertRegex(a, r"^[0-9a-f]{8}$")
        self.assertEqual(a, lambda_ssh.install_id(self.data))
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        self.assertNotEqual(a, lambda_ssh.install_id(other))

    def test_install_id_falls_back_to_a_stored_random_id(self):
        with mock.patch("uuid.getnode", return_value=(1 << 40) | 5):
            first = lambda_ssh.install_id(self.data)
            self.assertRegex(first, r"^[0-9a-f]{8}$")
            self.assertEqual(first, lambda_ssh.install_id(self.data))
        self.assertTrue(os.path.exists(os.path.join(self.data, "lambda", "install.json")))
        with mock.patch("uuid.getnode", return_value=(1 << 40) | 7):
            self.assertEqual(first, lambda_ssh.install_id(self.data))

    def test_key_files_are_private(self):
        key = lambda_ssh.ensure_key(self.data)
        iid = lambda_ssh.install_id(self.data)
        self.assertEqual(key["path"], os.path.join(self.data, "lambda", "ssh", "id_ed25519"))
        self.assertEqual(stat.S_IMODE(os.stat(key["path"]).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(key["path"])).st_mode), 0o700)
        self.assertTrue(key["public"].startswith("ssh-ed25519 "))
        self.assertTrue(key["public"].endswith(" klassify-" + iid))
        self.assertTrue(key["fingerprint"].startswith("SHA256:"))
        again = lambda_ssh.ensure_key(self.data)  # reused, not replaced
        self.assertEqual(again["fingerprint"], key["fingerprint"])

    def test_host_key_is_made_in_a_temp_dir_that_goes_away(self):
        made = []
        real = tempfile.mkdtemp

        def spy(*a, **kw):
            d = real(*a, **kw)
            made.append(d)
            return d

        with mock.patch("tempfile.mkdtemp", spy):
            private, public = lambda_ssh.new_host_key()
        self.assertIn("BEGIN OPENSSH PRIVATE KEY", private)
        self.assertTrue(public.startswith("ssh-ed25519 ") and public.endswith(" klassify-host"))
        self.assertTrue(made)
        for d in made:
            self.assertFalse(os.path.exists(d))

    def test_user_data_holds_the_host_key_only(self):
        private, public = lambda_ssh.new_host_key()
        text = lambda_ssh.user_data(private, public)
        self.assertTrue(text.startswith("#cloud-config\n"))
        self.assertIn("ssh_deletekeys: true", text)
        self.assertIn("ssh_genkeytypes: []", text)
        self.assertIn("ssh_keys:", text)
        self.assertIn("  ed25519_public: " + public, text)
        for line in private.strip().splitlines():
            self.assertIn("    " + line + "\n", text)
        self.assertNotIn("ubuntu", text)
        self.assertNotIn("ssh_authorized_keys", text)
        for secret in (HF_TOKEN, VLLM_KEY, LAMBDA_KEY):
            self.assertNotIn(secret, text)

    def test_known_hosts_is_private_and_pins_the_key(self):
        _, public = lambda_ssh.new_host_key()
        lambda_ssh.write_known_hosts(self.known_hosts, IP, public)
        self.assertEqual(stat.S_IMODE(os.stat(self.known_hosts).st_mode), 0o600)
        with open(self.known_hosts) as f:
            self.assertEqual(f.read(), IP + " " + " ".join(public.split()[:2]) + "\n")

    def test_free_port(self):
        p = lambda_ssh.free_port()
        self.assertGreater(p, 0)
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            busy = s.getsockname()[1]
            self.assertNotEqual(lambda_ssh.free_port(busy), busy)
        self.assertEqual(lambda_ssh.free_port(p), p)

    def test_redact(self):
        self.assertEqual(lambda_ssh.redact("a SECRET b SECRET2", ["SECRET", "", "SECRET2"]), "a [key] b [key]")
        self.assertEqual(lambda_ssh.redact("nothing", []), "nothing")


class RemoteTest(SshTestBase):
    def test_base_args_isolate_user_ssh_config(self):
        args = self.remote().base_args()
        self.assertEqual(args[0], self.ssh)
        joined = " ".join(args)
        for want in ("-F /dev/null", "IdentitiesOnly=yes", "IdentityAgent=none", "StrictHostKeyChecking=yes",
                     "GlobalKnownHostsFile=/dev/null", "BatchMode=yes", "UserKnownHostsFile=\"%s\"" % self.known_hosts,
                     "-i " + self.key_path):
            self.assertIn(want, joined)
        self.assertEqual(args[-1], "ubuntu@" + IP)
        self.assertNotIn(os.path.expanduser("~/.ssh"), joined)
        self.assertNotIn("/.ssh", joined)

    def test_known_hosts_option_is_quoted_and_escaped(self):
        r = lambda_ssh.Remote(IP, self.key_path, "/tmp/100%/a b/kh", lambda: [])
        self.assertIn('UserKnownHostsFile="/tmp/100%%/a b/kh"', r.base_args())
        with self.assertRaises(lambda_ssh.SshError) as cm:
            lambda_ssh.Remote(IP, self.key_path, '/tmp/a"b/kh', lambda: [])
        self.assertEqual(cm.exception.code, "ssh_failed")

    def test_the_fake_fails_on_an_unquoted_path_with_a_space(self):
        # what unquoted ssh would see: two files, neither of which exists
        argv = [self.ssh, "-o", "UserKnownHostsFile=" + self.known_hosts, "ubuntu@" + IP, "true"]
        r = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
        self.assertEqual(r.returncode, 255)
        self.assertIn(lambda_ssh.HOST_KEY_FAILED, r.stderr)
        argv[2] = 'UserKnownHostsFile="%s"' % self.known_hosts
        r = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
        self.assertNotIn(lambda_ssh.HOST_KEY_FAILED, r.stderr)

    def test_an_unknown_host_is_a_host_key_failure(self):
        res = lambda_ssh.Remote("203.0.113.99", self.key_path, self.known_hosts, lambda: []).run("gpu")
        self.assertEqual(res.code, "host_key_mismatch")

    def test_ssh_path_honours_the_environment(self):
        self.assertEqual(lambda_ssh.ssh_path(), self.ssh)
        with mock.patch.dict(os.environ):
            os.environ.pop("KLASS_SSH")
            self.assertEqual(lambda_ssh.ssh_path(), "/usr/bin/ssh")

    def test_run_builds_the_remote_command_and_parses_fields(self):
        res = self.remote().run("gpu")
        self.assertEqual(res.code, 0)
        self.assertEqual(res.fields["gpus"], "1")
        self.assertEqual(res.fields["gpu_name"], "NVIDIA RTX A6000")
        self.assertEqual(res.fields["driver"], "580.65.06")
        rec = self.ssh_records()[-1]
        self.assertEqual(rec["step"], "gpu")
        self.assertEqual(rec["argv"][-1], "sudo -n bash /home/ubuntu/klassify/remote.sh gpu")

    def test_run_quotes_arguments(self):
        self.remote().run("pull", ["a b", "c'd"])
        self.assertEqual(self.ssh_records()[-1]["argv"][-1],
                         "sudo -n bash /home/ubuntu/klassify/remote.sh pull 'a b' 'c'\"'\"'d'")

    def test_child_env_holds_only_path_home_and_lang(self):
        with mock.patch.dict(os.environ, {"HF_TOKEN": HF_TOKEN, "SECRET_THING": "x"}):
            self.remote().run("gpu")
        env = self.ssh_records()[-1]["env_keys"]
        self.assertTrue({"HOME", "LANG", "PATH"} <= set(env))
        self.assertFalse({"HF_TOKEN", "SECRET_THING"} & set(env))

    def test_upload_script_sends_the_script_on_stdin(self):
        self.remote().upload_script()
        rec = self.ssh_records()[-1]
        self.assertEqual(rec["argv"][-1], "mkdir -p /home/ubuntu/klassify && cat > /home/ubuntu/klassify/remote.sh")
        with open(SCRIPT, "rb") as f:
            data = f.read()
        self.assertEqual(rec["stdin_sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(rec["stdin_len"], len(data))

    def test_upload_failure_raises(self):
        fake_ssh.edit(self.state, lambda st: st.update(connect_fail=True))
        with self.assertRaises(lambda_ssh.SshError) as cm:
            self.remote().upload_script()
        self.assertEqual(cm.exception.code, "unreachable")

    def test_secrets_go_by_stdin_only(self):
        res = self.remote([HF_TOKEN]).run("download", [IMAGE, REPO, SHA, *DOWNLOAD_EXCLUDE], stdin_lines=[HF_TOKEN])
        self.assertEqual(res.code, 0)
        rec = self.ssh_records()[-1]
        self.assertEqual(rec["step"], "download")
        self.assertEqual(rec["argv"][-1].split()[4:7], ["download", IMAGE, REPO])
        self.assertEqual(rec["stdin_sha256"], hashlib.sha256((HF_TOKEN + "\n").encode()).hexdigest())
        self.assertEqual(rec["stdin_len"], len(HF_TOKEN) + 1)
        for r in self.ssh_records():
            self.assertNotIn(HF_TOKEN, json.dumps(r["argv"]))

    def test_output_is_redacted(self):
        fake_ssh.edit(self.state, lambda st: st["steps"].update(
            gpu={"out": "driver=1\nnote=" + VLLM_KEY + "\n", "err": "oops " + VLLM_KEY}))
        res = self.remote([VLLM_KEY]).run("gpu")
        self.assertNotIn(VLLM_KEY, res.out + res.err + json.dumps(res.fields))
        self.assertIn("[key]", res.out)
        self.assertIn("[key]", res.err)
        self.assertEqual(res.fields["note"], "[key]")

    def test_step_code_and_timeout(self):
        fake_ssh.edit(self.state, lambda st: st["steps"].update(pull={"out": "", "code": 3}))
        self.assertEqual(self.remote().run("pull", [IMAGE]).code, 3)
        fake_ssh.edit(self.state, lambda st: st["steps"].update(pull={"out": "", "code": 0, "seconds": 5}))
        started = time.time()
        res = self.remote().run("pull", [IMAGE], timeout=0.5)
        self.assertEqual(res.code, "timeout")
        self.assertLess(time.time() - started, 4)

    def test_host_key_mismatch_is_a_code(self):
        fake_ssh.edit(self.state, lambda st: st.update(host_key_mismatch=True))
        res = self.remote().run("gpu")
        self.assertEqual(res.code, "host_key_mismatch")
        self.assertIn(lambda_ssh.HOST_KEY_FAILED, res.err)
        with self.assertRaises(lambda_ssh.SshError) as cm:
            self.remote().upload_script()
        self.assertEqual(cm.exception.code, "host_key_mismatch")

    def test_connect_failure_is_reported_as_a_nonzero_code(self):
        fake_ssh.edit(self.state, lambda st: st.update(connect_fail=True))
        res = self.remote().run("gpu")
        self.assertEqual(res.code, 255)
        self.assertIn("Connection refused", res.err)

    def test_the_instance_ip_is_hidden_in_output(self):
        # ssh names the host in its errors; the IP never reaches a stored error or a route payload (R-P4-4)
        fake_ssh.edit(self.state, lambda st: st.update(connect_fail=True))
        res = self.remote().run("gpu")
        self.assertNotIn(IP, res.err)
        self.assertIn("[key]", res.err)
        with self.assertRaises(lambda_ssh.SshError) as cm:
            self.remote().upload_script()
        self.assertNotIn(IP, str(cm.exception))

    def test_run_takes_numbers_as_arguments(self):
        res = self.remote().run("vllm_start", [IMAGE, REPO, SHA, "bfloat16", 32768, 2, "hermes", "-", 0])
        self.assertEqual(res.code, 0)
        self.assertEqual(self.ssh_records()[-1]["argv"][-1].split()[-6:], ["bfloat16", "32768", "2", "hermes", "-", "0"])

    def test_a_missing_ssh_binary_is_a_failure_not_an_exception(self):
        with mock.patch.dict(os.environ, {"KLASS_SSH": os.path.join(self.tmp, "no-such-ssh")}):
            res = self.remote().run("gpu")
            self.assertFalse(res.ok)
            self.assertNotEqual(res.code, 0)
            with self.assertRaises(lambda_ssh.SshError) as cm:
                self.remote().upload_script()
            self.assertEqual(cm.exception.code, "ssh_failed")
            with self.assertRaises(lambda_ssh.SshError) as cm:
                self.remote().tunnel(lambda_ssh.free_port())
            self.assertEqual(cm.exception.code, "ssh_failed")


class TunnelTest(SshTestBase):
    def test_tunnel_serves_the_fake_and_ends_on_close(self):
        port = lambda_ssh.free_port()
        tun = self.remote().tunnel(port)
        self.addCleanup(tun.close)
        self.assertEqual(tun.port, port)
        self.assertTrue(tun.alive())
        models = _get("http://127.0.0.1:%d/v1/models" % port, {"Authorization": "Bearer " + VLLM_KEY})
        self.assertEqual(models["data"][0]["max_model_len"], 32768)
        self.assertEqual(models["data"][0]["id"], REPO)
        self.assertEqual(_get("http://127.0.0.1:%d/version" % port), {"version": "0.34.0"})
        argv = self.ssh_records()[0]["argv"]
        self.assertIn("ExitOnForwardFailure=yes", argv)
        self.assertIn("127.0.0.1:%d:127.0.0.1:8000" % port, argv)
        self.assertEqual(argv[-1], "cat > /dev/null")
        seen = [c for c in self.ssh_records() if c.get("path")]
        self.assertIn({"path": "/v1/models", "auth": "Bearer " + VLLM_KEY}, [{"path": c["path"], "auth": c["auth"]} for c in seen])
        tun.close()
        self.assertFalse(tun.alive())
        import socket
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1).close()

    def test_tunnel_drop(self):
        tun = self.remote().tunnel(lambda_ssh.free_port())
        self.addCleanup(tun.close)
        self.assertTrue(tun.alive())
        fake_ssh.edit(self.state, lambda st: st.update(drop_tunnels=True))
        deadline = time.time() + 1.0
        while tun.alive() and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(tun.alive())

    def test_tunnel_that_cannot_start_raises(self):
        fake_ssh.edit(self.state, lambda st: st.update(host_key_mismatch=True))
        with self.assertRaises(lambda_ssh.SshError) as cm:
            self.remote().tunnel(lambda_ssh.free_port())
        self.assertEqual(cm.exception.code, "host_key_mismatch")

    def test_fake_vllm_health_chat_and_delay(self):
        port = lambda_ssh.free_port()
        tun = self.remote().tunnel(port)
        self.addCleanup(tun.close)
        base = "http://127.0.0.1:%d" % port
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.assertEqual(opener.open(base + "/health", timeout=5).status, 200)
        fake_ssh.edit(self.state, lambda st: st["vllm"].update(health=False))
        with self.assertRaises(urllib.error.HTTPError) as cm:
            opener.open(base + "/health", timeout=5)
        self.assertEqual(cm.exception.code, 503)
        body = json.dumps({"model": REPO, "messages": [{"role": "user", "content": "hi"}]}).encode()
        req = urllib.request.Request(base + "/v1/chat/completions", data=body,
                                     headers={"Content-Type": "application/json"})
        out = json.loads(opener.open(req, timeout=5).read())
        self.assertIn("content", out["choices"][0]["message"])


class FakeHfCliTest(unittest.TestCase):
    """The fake download CLI reads arguments as the real ones do (L5: the controller's dry runs with huggingface_hub 2.8.0)."""

    OLD = ["download", REPO, "--revision", SHA, "--exclude", *DOWNLOAD_EXCLUDE]
    NEW = ["download", REPO, "--revision", SHA] + [a for p in DOWNLOAD_EXCLUDE for a in ("--exclude", p)]

    def test_hf_reads_the_patterns_after_one_exclude_as_filenames(self):
        repo, revision, names, warning = fake_hf_cli.select("hf", self.OLD[1:], fake_hf_cli.QWEN_FILES)
        self.assertEqual((repo, revision, names), (REPO, SHA, []))  # allow_patterns = the 9 patterns: 0 files
        self.assertIn("Ignoring `--include` and `--exclude`", warning)
        self.assertEqual(fake_hf_cli.select("hf", self.OLD[1:], QWEN_AND_BIN)[2],  # only what an excluded pattern names
                         ["original/consolidated.00.pth", "original/params.json"])

    def test_hf_takes_one_exclude_per_pattern(self):
        self.assertEqual(fake_hf_cli.select("hf", self.NEW[1:], QWEN_AND_BIN)[2], list(fake_hf_cli.QWEN_FILES))

    def test_huggingface_cli_takes_every_pattern_after_one_exclude_and_only_the_last_of_many(self):
        self.assertEqual(fake_hf_cli.select("huggingface-cli", self.OLD[1:], QWEN_AND_BIN)[2],
                         list(fake_hf_cli.QWEN_FILES))
        self.assertEqual(fake_hf_cli.select("huggingface-cli", self.NEW[1:], QWEN_AND_BIN)[2],
                         list(fake_hf_cli.QWEN_FILES) + ["pytorch_model.bin"])  # only original/* left out


class RemoteScriptTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = os.path.realpath(self._tmp.name)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.docker_calls = os.path.join(self.tmp, "docker.jsonl")
        self.grep_calls = os.path.join(self.tmp, "grep.jsonl")
        self.curl_calls = os.path.join(self.tmp, "curl.jsonl")
        self.sudo_calls = os.path.join(self.tmp, "sudo.jsonl")
        self.rootfs = os.path.join(self.tmp, "root")
        self.hf = os.path.join(self.rootfs, "home/ubuntu/klassify/hf")

    def bash(self, *args, stdin="", rootfs=False, env=None, via_sudo=False):
        full_env = {"PATH": self.bin + ":" + BASH_PATH, "HOME": self.tmp, "LANG": "C"}
        if rootfs:
            full_env["KLASSIFY_ROOTFS"] = self.rootfs
        full_env.update(env or {})
        cmd = ["sudo", "-n", "bash", SCRIPT, *args] if via_sudo else ["bash", SCRIPT, *args]
        return subprocess.run(cmd, input=stdin, capture_output=True, text=True, env=full_env, timeout=60)

    def docker_shim(self, tail=""):
        _write_shim(self.bin, "docker", self.docker_calls, tail)

    def test_remote_script_parses(self):
        r = subprocess.run(["bash", "-n", SCRIPT], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_watchdog_decide(self):
        table = [(("2200", "1000", "0", "12", "20"), "terminate"),
                 (("2199", "1000", "0", "12", "20"), "wait"),
                 (("44200", "1000", "1", "12", "20"), "terminate"),
                 (("44199", "1000", "1", "12", "20"), "wait"),
                 (("10001000", "1000", "1", "none", "20"), "wait"),
                 (("44200", "1000", "0", "12", "none"), "terminate")]
        for args, want in table:
            with self.subTest(args=args):
                r = self.bash("watchdog_decide", *args)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout.strip(), want)

    def test_watchdog_decide_refuses_non_numbers(self):
        r = self.bash("watchdog_decide", "1", "x$(id)", "0", "12", "20")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")

    def test_heartbeat_and_tick_terminate_with_the_key_file(self):
        _write_shim(self.bin, "curl", self.curl_calls, 'print("{}")')
        etc = os.path.join(self.rootfs, "etc/klassify")
        r = self.bash("heartbeat", "1", "12", "20", rootfs=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(etc, "heartbeat")) as f:
            ts, running, limit, idle = f.read().split()
        self.assertLess(abs(int(ts) - time.time()), 30)
        self.assertEqual((running, limit, idle), ("1", "12", "20"))
        with open(os.path.join(etc, "watchdog.conf"), "w") as f:
            f.write("INSTANCE_ID=0920582c7ff041399e4c4a2f3b1a9d11\nAPI_BASE=https://lambda.example/api/v1\n")
        with open(os.path.join(etc, "auth"), "w") as f:
            f.write("Authorization: Bearer %s\n" % LAMBDA_KEY)
        r = self.bash("watchdog_tick", rootfs=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(_calls(self.curl_calls), [])  # a fresh heartbeat: wait
        with open(os.path.join(etc, "heartbeat"), "w") as f:
            f.write("1000 0 12 20\n")
        r = self.bash("watchdog_tick", rootfs=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(_calls(self.curl_calls), [[
            "-sS", "--max-time", "20", "-H", "@" + os.path.join(etc, "auth"), "-H", "Content-Type: application/json",
            "-d", '{"instance_ids":["0920582c7ff041399e4c4a2f3b1a9d11"]}',
            "https://lambda.example/api/v1/instance-operations/terminate"]])
        self.assertNotIn(LAMBDA_KEY, json.dumps(_calls(self.curl_calls)))

    def inspecting_docker(self, answers):
        """A docker shim: `inspect --format F klassify-vllm` prints answers[F], or fails as for no container when
        answers is None; `image inspect` prints the pinned image's repo digest."""
        self.docker_shim("a = sys.argv[1:]\n"
                         "answers = %r\n"
                         "if a[:1] == ['inspect']:\n"
                         "    if answers is None:\n"
                         "        sys.stderr.write('Error: No such object\\n'); sys.exit(1)\n"
                         "    print(answers[a[2]])\n"
                         "elif a[:2] == ['image', 'inspect']:\n"
                         "    print(%r)\n" % (answers, IMAGE))

    def test_vllm_info_reports_restarts_and_state(self):  # L2: a crash loop is seen without waiting for /health
        self.inspecting_docker({"{{.State.Running}}": "false", "{{.Image}}": "sha256:" + "c" * 64,
                                "{{.RestartCount}}": "4", "{{.State.Status}}": "restarting"})
        r = self.bash("vllm_info")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ["image_digest=" + DIGEST, "running=0", "restarts=4", "state=restarting"])

    def test_vllm_log_is_the_containers_last_50_lines(self):  # L3: enough for a Python traceback
        self.docker_shim('print("Traceback (most recent call last):")')
        r = self.bash("vllm_log")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "Traceback (most recent call last):\n")
        self.assertEqual(_calls(self.docker_calls), [["logs", "--tail", "50", "klassify-vllm"]])

    def test_vllm_info_with_no_container(self):
        self.inspecting_docker(None)
        r = self.bash("vllm_info")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ["image_digest=", "running=0", "restarts=0", "state=missing"])

    def test_vllm_start_matches_the_design_command(self):
        _write_shim(self.bin, "sudo", self.sudo_calls, 'os.execvp(sys.argv[2], sys.argv[2:])')
        self.docker_shim('print("container-id-0001") if sys.argv[1] == "run" else None')
        r = self.bash("vllm_start", IMAGE, REPO, SHA, "bfloat16", "32768", "1", "hermes", "-", "0",
                      stdin=VLLM_KEY + "\n", via_sudo=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("container=container-id-0001", r.stdout.splitlines())
        calls = _calls(self.docker_calls)
        self.assertEqual(calls[0], ["rm", "-f", "klassify-vllm"])
        self.assertEqual(calls[1], [
            "run", "-d", "--name", "klassify-vllm", "--gpus", "all", "--ipc=host", "--restart", "unless-stopped",
            "-p", "127.0.0.1:8000:8000", "-v", "/home/ubuntu/klassify/hf:/root/.cache/huggingface",
            "-e", "HF_HUB_OFFLINE=1", "-e", "VLLM_API_KEY", IMAGE,
            "--model", REPO, "--revision", SHA, "--served-model-name", REPO, "--dtype", "bfloat16",
            "--max-model-len", "32768", "--gpu-memory-utilization", "0.90", "--tensor-parallel-size", "1",
            "--enable-auto-tool-choice", "--tool-call-parser", "hermes", "--generation-config", "auto"])
        self.assertEqual(len(calls), 2)
        for argv in calls + _calls(self.sudo_calls):
            self.assertNotIn(VLLM_KEY, json.dumps(argv))

    def test_vllm_start_optional_flags(self):
        self.docker_shim()
        r = self.bash("vllm_start", IMAGE, REPO, SHA, "auto", "8192", "4", "-", "qwen3", "1", stdin=VLLM_KEY + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        run = _calls(self.docker_calls)[1]
        self.assertIn("VLLM_ENABLE_CUDA_COMPATIBILITY=1", run)
        self.assertEqual(run[run.index("VLLM_ENABLE_CUDA_COMPATIBILITY=1") - 1], "-e")
        self.assertLess(run.index("VLLM_ENABLE_CUDA_COMPATIBILITY=1"), run.index(IMAGE))
        self.assertNotIn("--enable-auto-tool-choice", run)
        self.assertNotIn("--tool-call-parser", run)
        i = run.index("--reasoning-parser")
        self.assertEqual(run[i:i + 4], ["--reasoning-parser", "qwen3", "--generation-config", "auto"])
        self.assertEqual(run[run.index("--tensor-parallel-size") + 1], "4")
        self.assertNotIn(VLLM_KEY, json.dumps(_calls(self.docker_calls)))

    def _download(self, leak=False, token=HF_TOKEN, locked=False):
        _write_shim(self.bin, "grep", self.grep_calls, 'os.execv("/usr/bin/grep", ["grep"] + sys.argv[1:])')
        hf = self.hf
        tail = (
            'if sys.argv[1] == "run":\n'
            '    t = os.environ.get("HF_TOKEN", "")\n'
            '    os.makedirs(%r, exist_ok=True)\n'
            '    open(os.path.join(%r, "token"), "w").write(t)\n'
            '    os.makedirs(os.path.join(%r, "blobs"), exist_ok=True)\n'
            '    open(os.path.join(%r, "blobs", "model"), "w").write("weights")\n'
            '    if %r:\n'
            '        open(os.path.join(%r, "blobs", "leak"), "w").write("x " + t + " y")\n'
            '    if %r:\n'
            '        p = os.path.join(%r, "blobs", "locked")\n'
            '        open(p, "w").write("nothing")\n'
            '        os.chmod(p, 0)\n'
        ) % (hf, hf, hf, hf, leak, hf, locked, hf)
        self.docker_shim("import os\n" + tail + self.hf_cli())
        return self.bash("download", IMAGE, REPO, SHA, *DOWNLOAD_EXCLUDE, stdin=token + "\n", rootfs=True)

    @staticmethod
    def hf_cli(files=None, entries=("hf", "huggingface-cli"), absent=()):
        """Shim lines that hand `docker run ... download` to tests/fake_hf_cli.py, which parses the arguments as the
        image's CLI does and writes what they select of `files` (default: a Qwen2.5-like repository) into the cache;
        an entrypoint in `absent` is not in the image (docker's 127)."""
        return ("if sys.argv[1] == 'run':\n"
                "    e = sys.argv[sys.argv.index('--entrypoint') + 1]\n"
                "    if e in %r:\n"
                "        sys.exit(127)\n"
                "    if e in %r:\n"
                "        sys.path.insert(0, %r)\n"
                "        import fake_hf_cli\n"
                "        files = %r\n"
                "        sys.exit(fake_hf_cli.from_docker(sys.argv[1:], *(() if files is None else (files,))))\n"
                % (tuple(absent), tuple(entries), os.path.dirname(os.path.abspath(__file__)), files))

    def snapshot(self, sha=SHA):
        top = os.path.join(self.hf, "hub", "models--" + REPO.replace("/", "--"), "snapshots", sha)
        return sorted(os.path.relpath(os.path.join(d, n), top) for d, _, names in os.walk(top) for n in names)

    def test_download_never_puts_the_token_in_an_argv(self):
        r = self._download()
        self.assertEqual(r.returncode, 0, (r.stderr, _token_holders(HF_TOKEN)))
        self.assertIn("token_cleared=1", r.stdout.splitlines())
        self.assertFalse(os.path.exists(os.path.join(self.hf, "token")))
        run = [c for c in _calls(self.docker_calls) if c[0] == "run"][0]
        self.assertEqual(run[:3], ["run", "--rm", "-e"])
        self.assertEqual(run[3], "HF_TOKEN")
        self.assertIn(["--entrypoint", "hf"], [run[i:i + 2] for i in range(len(run) - 1)])
        i = run.index(IMAGE)
        self.assertEqual(run[i + 1:i + 5], ["download", REPO, "--revision", SHA])
        self.assertEqual(run[i + 5:], [a for p in DOWNLOAD_EXCLUDE for a in ("--exclude", p)])  # L5: one per pattern
        greps = _calls(self.grep_calls)
        self.assertTrue(greps)  # the check ran, and read its pattern from a descriptor
        for argv in _calls(self.docker_calls) + greps:
            self.assertNotIn(HF_TOKEN, json.dumps(argv))
        self.assertNotIn(HF_TOKEN, r.stdout + r.stderr)

    def _process(self, pid, environ):
        """A process for the helper's environment scan, which reads $KLASSIFY_ROOTFS/proc in the tests."""
        d = os.path.join(self.rootfs, "proc", str(pid))
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "environ"), "wb") as f:
            f.write(environ)

    def test_download_finds_the_token_in_another_processs_environment(self):
        self._process(4242, b"PATH=/usr/bin\0HF_TOKEN=" + HF_TOKEN.encode() + b"\0LANG=C\0")
        self._process(4243, b"PATH=/usr/bin\0")
        r = self._download()
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("token_left=1", r.stdout.splitlines())
        self.assertNotIn("token_cleared=1", r.stdout.splitlines())
        self.assertNotIn(HF_TOKEN, r.stdout + r.stderr)

    def test_download_passes_when_no_other_process_holds_the_token(self):
        self._process(4242, b"PATH=/usr/bin\0LANG=C\0")
        r = self._download()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("token_cleared=1", r.stdout.splitlines())

    def test_download_reports_a_token_left_behind(self):
        r = self._download(leak=True)
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("token_left=1", r.stdout.splitlines())
        self.assertNotIn("token_cleared=1", r.stdout.splitlines())
        self.assertNotIn(HF_TOKEN, r.stdout + r.stderr)

    def test_download_finds_the_token_next_to_an_unreadable_file(self):
        r = self._download(leak=True, locked=True)  # grep errors on the locked file but must still report the match
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("token_left=1", r.stdout.splitlines())
        self.assertNotIn("token_cleared=1", r.stdout.splitlines())

    def test_download_fails_closed_on_a_file_it_cannot_read(self):
        r = self._download(locked=True)
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("token_left=1", r.stdout.splitlines())

    def test_download_without_a_token_passes_none_and_skips_the_check(self):
        r = self._download(token="")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("token_cleared=1", r.stdout.splitlines())
        run = [c for c in _calls(self.docker_calls) if c[0] == "run"][0]
        self.assertNotIn("HF_TOKEN", run)
        self.assertEqual(_calls(self.grep_calls), [])

    def test_download_falls_back_to_huggingface_cli(self):
        # huggingface_hub < 1.0 (argparse, nargs="*"): one --exclude with every pattern, since a repeated one keeps the last
        self.docker_shim(self.hf_cli(QWEN_AND_BIN, absent=("hf",)))
        r = self.bash("download", IMAGE, REPO, SHA, *DOWNLOAD_EXCLUDE, stdin="\n", rootfs=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        runs = [c for c in _calls(self.docker_calls) if c[0] == "run"]
        self.assertEqual([c[c.index("--entrypoint") + 1] for c in runs], ["hf", "huggingface-cli"])
        self.assertEqual(runs[1][runs[1].index("--revision") + 2:], ["--exclude", *DOWNLOAD_EXCLUDE])
        self.assertIn("weights=1", r.stdout.splitlines())
        self.assertEqual(self.snapshot(), sorted(fake_hf_cli.QWEN_FILES))

    def test_download_with_hf_fetches_the_weights_and_skips_the_excluded(self):  # L5
        self.docker_shim(self.hf_cli(QWEN_AND_BIN))
        r = self.bash("download", IMAGE, REPO, SHA, *DOWNLOAD_EXCLUDE, stdin="\n", rootfs=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ["token_cleared=1", "weights=1"])
        self.assertEqual(self.snapshot(), sorted(fake_hf_cli.QWEN_FILES))  # no .bin, nothing under original/
        self.assertNotIn("Ignoring", r.stderr)

    def test_download_counts_every_weight_shard(self):
        files = ("config.json", "model.safetensors.index.json", "model-00001-of-00002.safetensors",
                 "model-00002-of-00002.safetensors", "original/consolidated.00.pth", "original/params.json")
        self.docker_shim(self.hf_cli(files))
        r = self.bash("download", IMAGE, REPO, SHA, *DOWNLOAD_EXCLUDE, stdin="\n", rootfs=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("weights=2", r.stdout.splitlines())
        self.assertEqual(self.snapshot(), sorted(files[:4]))

    def test_a_download_that_leaves_no_weights_fails(self):  # L5: never on to vLLM with an empty snapshot
        self.docker_shim(self.hf_cli(("config.json", "pytorch_model.bin")))
        r = self.bash("download", IMAGE, REPO, SHA, *DOWNLOAD_EXCLUDE, stdin=HF_TOKEN + "\n", rootfs=True)
        self.assertEqual(r.returncode, 4, (r.stderr, _token_holders(HF_TOKEN)))
        self.assertEqual(r.stdout.splitlines(), ["token_cleared=1", "weights=0"])
        self.assertIn("no .safetensors", r.stderr)
        self.assertNotIn(HF_TOKEN, r.stdout + r.stderr)

    def test_a_download_with_no_snapshot_fails(self):  # what live run 3 got: nothing matched, nothing written, exit 0
        self.docker_shim(self.hf_cli(()))
        r = self.bash("download", IMAGE, REPO, SHA, *DOWNLOAD_EXCLUDE, stdin="\n", rootfs=True)
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertIn("weights=0", r.stdout.splitlines())

    def test_a_failed_download_keeps_its_code(self):
        self.docker_shim('if sys.argv[1] == "run":\n    sys.exit(1)')
        r = self.bash("download", IMAGE, REPO, SHA, *DOWNLOAD_EXCLUDE, stdin="\n", rootfs=True)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ["token_cleared=1"])

    def test_pull_and_info_steps(self):
        self.docker_shim('if sys.argv[1:3] == ["image", "inspect"]:\n    print("sha256:abc123")')
        r = self.bash("pull", IMAGE)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("image_id=sha256:abc123", r.stdout.splitlines())
        self.assertEqual(_calls(self.docker_calls)[0][0], "pull")


if __name__ == "__main__":
    unittest.main()
