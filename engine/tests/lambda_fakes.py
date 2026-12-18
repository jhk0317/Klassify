"""The Lambda fakes together, for the Lambda manager's tests: the fake Lambda API (tests/fake_lambda_api.py), the fake
Hugging Face Hub (tests/fake_hf.py) and the fake ssh (tests/fake_ssh.py, with tests/fake_vllm.py behind its tunnels), all
on 127.0.0.1, and real engine Contexts whose secrets hold the test keys.

LambdaFakes(tmp) starts the fakes and points KLASS_LAMBDA_BASE_URL, KLASS_HF_BASE_URL and KLASS_SSH at them; close()
stops every manager it made (tunnels close, nothing is terminated), closes the contexts, stops the fakes and puts the
three variables back, whatever fails on the way. The client's pacing gaps are zero while the fakes run, so a launch
takes no real second per request. restart() is the app quitting and opening again on the same data folder: the manager
stops, its context closes, and a new context gets the same secrets. Key strings are built at run time so the repository
never holds a key-looking literal.
"""
import json
import os
import time

from klass_app import hf_check, lambda_api
from klass_app.lambda_manager import IMAGE, VLLM_VERSION, LambdaManager
from klass_app.probe import CONTEXT_HEADROOM_TOKENS
from klass_app.server import build_context
from tests import fake_hf, fake_lambda_api, fake_ssh
from tests.helpers import seed_path

LAMBDA_KEY = "fake-lambda-key-" + "0001"
HF_TOKEN = "fake-hf-token-" + "0001"
VLLM_KEY = "fake-vllm-key-" + "0001"
REPO = "Qwen/Qwen2.5-1.5B-Instruct"
DIGEST = IMAGE.split("@", 1)[1]
_VARS = ("KLASS_LAMBDA_BASE_URL", "KLASS_HF_BASE_URL", "KLASS_SSH")


def add_lambda_endpoint(ctx, repo, vllm_key, **overrides):
    """Runs the Hugging Face check for repo (on whatever KLASS_HF_BASE_URL names) and creates the Lambda endpoint the way
    the route will, with vllm_key as its server key. The live test (tests/lambda_live.py) uses it too."""
    min_context = ctx.probes.env()["longest_chars"] + CONTEXT_HEADROOM_TOKENS
    check = hf_check.check(repo, ctx.secrets.get("huggingface"), min_context=min_context)
    if check["blocks"]:
        raise AssertionError("the check blocked %s: %s" % (repo, check["blocks"]))
    max_len = min(check["max_context"], 32768)
    config = {"repo": repo, "revision": check["sha"], "vllm_version": VLLM_VERSION, "image_digest": DIGEST,
              "dtype": check["dtype"], "max_model_len": max_len, "max_model_len_reduced": max_len < check["max_context"],
              "gpu_memory_utilization": 0.9, "tool_call_parser": check["parser"], "parser_auto": True,
              "reasoning_parser": check["reasoning_parser"],
              "generation_config": {"mode": "auto", "defaults": check["generation_defaults"]},
              "quantization": check["quantization"], "weights_bytes": check["weights_bytes"],
              "download_bytes": check["download_bytes"], "tensor_heads": check["attention_heads"],
              "kv_bytes_per_token": check["kv_bytes_per_token"], "kv_heads": check["kv_heads"], "max_context": check["max_context"],
              "token_needed": bool(check["private"] or check["gated"])}
    config.update(overrides)
    endpoint = ctx.app.add_lambda_endpoint(config)
    ctx.secrets.set("endpoint:" + endpoint["id"], vllm_key)
    return endpoint


def _lines(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


class LambdaFakes:
    def __init__(self, tmp, *, boot_seconds=0.2):
        self.tmp = tmp
        self.lambda_state = os.path.join(tmp, "lambda_state.json")
        self.lambda_calls_file = os.path.join(tmp, "lambda_calls.jsonl")
        fake_lambda_api.edit(self.lambda_state, lambda s: s.update(calls_file=self.lambda_calls_file,
                                                                     boot_seconds=boot_seconds))
        self._lambda_server, self.lambda_base = fake_lambda_api.serve(self.lambda_state)
        self._hf_server, self.hf_base = fake_hf.serve(os.path.join(tmp, "hf_state.json"))
        bin_dir = os.path.join(tmp, "bin")
        os.makedirs(bin_dir)
        self.ssh_calls_file = os.path.join(tmp, "ssh_calls.jsonl")
        self.ssh = fake_ssh.install(bin_dir, {"calls_file": self.ssh_calls_file})
        self.ssh_state = os.path.join(bin_dir, fake_ssh.STATE_NAME)
        self._env = {name: os.environ.get(name) for name in _VARS}
        os.environ.update(KLASS_LAMBDA_BASE_URL=self.lambda_base, KLASS_HF_BASE_URL=self.hf_base, KLASS_SSH=self.ssh)
        self._gaps = (lambda_api.MIN_GAP, lambda_api.LAUNCH_GAP)
        lambda_api.MIN_GAP = lambda_api.LAUNCH_GAP = 0.0
        # a space in the path, like ~/Library/Application Support on a Mac: known_hosts lives under it
        self.data_dir = os.path.join(tmp, "Application Support", "Klassify")
        self.contexts = []
        self.context = None

    # --- the engine -------------------------------------------------------------------------------------------
    def ctx(self, **manager_kwargs):
        """A real Context (no workers) with the Lambda key and the HF token set, and ctx.lambda_mgr the manager under
        test (interval and boot_poll 0.05 unless given). Every endpoint's vLLM key set so far is set in it too."""
        ctx = build_context(self.data_dir, seed_path(), workers=False)
        ctx.secrets.set("lambda", LAMBDA_KEY)
        ctx.secrets.set("huggingface", HF_TOKEN)
        for endpoint in ctx.app.endpoints():
            ctx.secrets.set("endpoint:" + endpoint["id"], VLLM_KEY)
        kwargs = {"interval": 0.05, "boot_poll": 0.05}
        kwargs.update(manager_kwargs)
        ctx.lambda_mgr = LambdaManager(ctx, **kwargs)
        self.contexts.append(ctx)
        self.context = ctx
        return ctx

    def restart(self, **manager_kwargs):
        """The app quits and opens again: the current manager stops (it terminates nothing), its context closes, and a
        new ctx() on the same data folder is returned. Its manager is not started."""
        old = self.context
        self.contexts.remove(old)
        self._close_context(old)
        return self.ctx(**manager_kwargs)

    def stop_lambda(self):
        """The fake Lambda API goes away: requests to it fail to connect until start_lambda()."""
        self._lambda_server.shutdown()
        self._lambda_server.server_close()
        self._lambda_server = None

    def start_lambda(self):
        """The fake Lambda API comes back on its old port, with the state it had."""
        port = int(self.lambda_base.rsplit(":", 1)[1].split("/")[0])
        self._lambda_server, base = fake_lambda_api.serve(self.lambda_state, port)
        assert base == self.lambda_base

    def endpoint(self, repo=REPO, **overrides):
        """Runs the Hugging Face check on the fake Hub and creates the Lambda endpoint the way the route will (the
        parser it picked, the largest context up to 32768); overrides change config fields (another dtype
        makes another endpoint of the same repository). Its vLLM key is set."""
        return add_lambda_endpoint(self.context, repo, VLLM_KEY, **overrides)

    @staticmethod
    def wait(pred, timeout=10.0):
        """pred()'s first true value, polled every 20 ms; AssertionError after timeout seconds."""
        deadline = time.monotonic() + timeout
        while True:
            value = pred()
            if value:
                return value
            if time.monotonic() > deadline:
                raise AssertionError("timed out after %.1f s" % timeout)
            time.sleep(0.02)

    # --- what the fakes saw, and changing them -----------------------------------------------------------------
    def lambda_calls(self):
        """Every Lambda API request: {"method", "path", "auth", "body"}."""
        return _lines(self.lambda_calls_file)

    def ssh_calls(self):
        """Every ssh call ({"argv", "step", "stdin_sha256", "stdin_len", "env_keys"}), oldest first."""
        return [c for c in _lines(self.ssh_calls_file) if "argv" in c]

    def vllm_calls(self):
        """Every request the fake vLLM got through a tunnel: {"path", "auth"}."""
        return [c for c in _lines(self.ssh_calls_file) if "path" in c]

    def step_calls(self, step):
        return [c for c in self.ssh_calls() if c["step"] == step]

    def edit_lambda(self, fn):
        return fake_lambda_api.edit(self.lambda_state, fn)

    def edit_ssh(self, fn):
        fake_ssh.edit(self.ssh_state, fn)

    def set_step(self, step, **spec):
        """What the fake ssh answers for a remote step: out, err, code, seconds."""
        self.edit_ssh(lambda st: st["steps"].__setitem__(step, spec))

    def clear_step(self, step):
        self.edit_ssh(lambda st: st["steps"].pop(step, None))

    def set_vllm(self, **fields):
        self.edit_ssh(lambda st: st["vllm"].update(fields))

    def instances(self):
        """The fake's instances by id (a terminated one is gone from it)."""
        return self.edit_lambda(lambda s: dict(s["instances"]))

    # --- the end ----------------------------------------------------------------------------------------------
    def _close_context(self, ctx):
        try:
            if ctx.lambda_mgr is not None:
                ctx.lambda_mgr.stop()
            # a probe still running loses its tunnel above and ends within moments; let it write before the store closes
            self.wait(lambda: not any(ctx.app.probe_active(e["id"]) for e in ctx.app.endpoints()), timeout=20)
        finally:
            ctx.close()

    def close(self):
        """Every step runs even when one before it fails (a probe that never ends, a server already stopped), so the
        variables and the pacing gaps never leak into later tests; the first failure is raised at the end."""
        failures = []

        def attempt(fn, *args):
            try:
                fn(*args)
            except BaseException as e:  # noqa: BLE001  re-raised below, after the rest has run
                failures.append(e)

        for ctx in reversed(self.contexts):
            attempt(self._close_context, ctx)
        self.contexts = []
        for server in (self._lambda_server, self._hf_server):
            if server is not None:
                attempt(server.shutdown)
                attempt(server.server_close)
        for name, value in self._env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        lambda_api.MIN_GAP, lambda_api.LAUNCH_GAP = self._gaps
        if failures:
            raise failures[0]
