import copy
import json
import os
import shutil
import tempfile
import unittest

from klass_app import hf_check
from klass_app.hf_check import CheckError, check, default_choice, fit, kv_bytes_per_token, pick_parser, prep_seconds
from tests import fake_hf, fake_lambda_api

TOKEN = "fake-hf-token-0001"
GIB = 2**30


def _types():
    return [{"name": t["instance_type"]["name"], "gpus": t["instance_type"]["specs"]["gpus"],
             "gpu_memory_gb": int(t["instance_type"]["gpu_description"].split("(")[1].split()[0]),
             "bf16": "Quadro" not in t["instance_type"]["gpu_description"],
             "price_cents_per_hour": t["instance_type"]["price_cents_per_hour"],
             "regions": [r["name"] for r in t["regions_with_capacity_available"]]}
            for t in copy.deepcopy(fake_lambda_api.FIXTURE_TYPES).values()]


def _gpu(name):
    return next(t for t in _types() if t["name"] == name)


def _model(layers, kv, head, heads, weights):
    return {"weights_bytes": weights, "layers": layers, "kv_heads": kv, "head_dim": head, "attention_heads": heads,
            "kv_bytes_per_token": kv_bytes_per_token(layers, kv, head)}


QWEN15 = _model(28, 2, 128, 12, 3087467144)
QWEN7 = _model(28, 4, 128, 28, 15231233024)


class FitTest(unittest.TestCase):
    def test_kv_bytes_per_token_qwen(self):
        self.assertEqual(kv_bytes_per_token(24, 2, 64), 12_288)
        self.assertEqual(kv_bytes_per_token(28, 2, 128), 28_672)
        self.assertEqual(kv_bytes_per_token(28, 4, 128), 57_344)

    def test_qwen15_fits_a10_with_exact_need(self):
        r = fit(QWEN15, _gpu("gpu_1x_a10"), context=32768)
        self.assertEqual(r["need_bytes"], 8_993_047_176)
        self.assertEqual(r["have_bytes"], 23_192_823_398)
        self.assertEqual(r["verdict"], "fits")
        self.assertIsNone(r["why"])

    def test_qwen7_is_tight_on_a10_and_fits_a6000_and_a100(self):
        a10 = fit(QWEN7, _gpu("gpu_1x_a10"), context=32768)
        self.assertEqual(a10["verdict"], "tight")
        self.assertEqual(a10["need_bytes"], 19_257_764_864)
        self.assertEqual(fit(QWEN7, _gpu("gpu_1x_a6000"), context=32768)["verdict"], "fits")
        self.assertEqual(fit(QWEN7, _gpu("gpu_1x_a100"), context=32768)["verdict"], "fits")

    def test_too_big(self):
        big = _model(80, 8, 128, 64, 140 * GIB)
        r = fit(big, _gpu("gpu_1x_a100"), context=32768)
        self.assertEqual((r["verdict"], r["why"]), ("no", "too_big"))

    def test_rtx6000_has_no_bf16(self):
        r = fit(QWEN15, _gpu("gpu_1x_rtx6000"), context=32768)
        self.assertEqual((r["verdict"], r["why"]), ("no", "no_bf16"))

    def test_heads_must_divide_by_gpu_count(self):
        r = fit(QWEN15, _gpu("gpu_8x_a100"), context=32768)
        self.assertEqual((r["verdict"], r["why"]), ("no", "heads_split"))

    def test_default_choice(self):
        self.assertEqual(default_choice(QWEN15, _types(), context=32768), ("gpu_1x_a6000", "us-west-1"))
        types = _types()
        _gpu_named = next(t for t in types if t["name"] == "gpu_1x_a6000")
        _gpu_named["regions"] = []
        self.assertEqual(default_choice(QWEN7, types, context=32768), ("gpu_1x_a100", "us-west-2"))
        self.assertIsNone(default_choice(QWEN7, [], context=32768))

    def test_unknown_memory_never_fits(self):
        unknown = {"verdict": "no", "why": "unknown_memory", "need_bytes": None, "have_bytes": None}
        for memory in (None, 0, -48, "48", True, 47.5):
            self.assertEqual(fit(QWEN15, dict(_gpu("gpu_1x_a6000"), gpu_memory_gb=memory), context=32768), unknown, memory)
        for gpus in (None, 0, "1", True):
            self.assertEqual(fit(QWEN15, dict(_gpu("gpu_1x_a6000"), gpus=gpus), context=32768), unknown, gpus)
        types = [dict(t, gpu_memory_gb=None) if t["name"] == "gpu_1x_a6000" else t for t in _types()]
        self.assertEqual(default_choice(QWEN15, types, context=32768), ("gpu_1x_a10", "us-east-1"))

    def test_default_choice_never_picks_an_unpriced_type(self):
        unpriced = {"name": "gpu_1x_free", "gpus": 1, "gpu_memory_gb": 80, "bf16": True, "price_cents_per_hour": None,
                    "regions": ["us-west-1"]}
        self.assertEqual(default_choice(QWEN15, [unpriced] + _types(), context=32768), ("gpu_1x_a6000", "us-west-1"))
        self.assertIsNone(default_choice(QWEN15, [unpriced], context=32768))

    def test_unknown_shape_never_fits(self):
        m = dict(QWEN15, kv_bytes_per_token=None)
        r = fit(m, _gpu("gpu_1x_a100"), context=32768)
        self.assertEqual((r["verdict"], r["why"]), ("no", "unknown_shape"))
        self.assertIsNone(default_choice(m, _types(), context=32768))
        m = dict(QWEN15, attention_heads=None)
        self.assertEqual(fit(m, _gpu("gpu_1x_a100"), context=32768)["why"], "unknown_shape")

    def test_kv_term_holds_at_least_one_full_length_sequence(self):
        # vLLM refuses to start when its KV cache cannot hold max_model_len tokens: 262144 tokens cost more than 4 x 32k.
        big = _model(80, 8, 128, 64, 10 * GIB)
        h100 = _gpu("gpu_1x_h100_pcie")
        self.assertEqual(fit(big, h100, context=32768)["verdict"], "fits")
        self.assertEqual(fit(big, h100, context=131072)["verdict"], "fits")
        self.assertNotEqual(fit(big, h100, context=262144)["verdict"], "fits")
        self.assertGreaterEqual(fit(big, h100, context=262144)["need_bytes"], 262144 * big["kv_bytes_per_token"])

    def test_prep_estimate(self):
        self.assertEqual(prep_seconds(3_087_467_144), 675)


class ParserTest(unittest.TestCase):
    def test_parser_table(self):
        cases = [
            ("<tool_call>", "qwen2", "Qwen/Qwen2.5-7B-Instruct", ("hermes", None)),
            ("<tool_call><think>", "qwen3", "Qwen/Qwen3-4B", ("hermes", "qwen3")),
            ("<function=x><tool_call>", "qwen3_moe", "Qwen/Qwen3-Coder-30B-A3B-Instruct", ("qwen3_xml", None)),
            ("<|python_tag|>", "llama", "meta-llama/Llama-3.1-8B-Instruct", ("llama3_json", None)),
            ("Environment: ipython", "llama", "x/y", ("llama3_json", None)),
            ("[TOOL_CALLS]", "mistral", "mistralai/Mistral-7B-Instruct-v0.3", ("mistral", None)),
            ("{{ x }}", "gemma2", "google/gemma-2-2b-it", (None, None)),
            (None, "gemma2", "google/gemma-2-2b-it", (None, None)),
            ("<tool_call><think>", "other", "x/y", ("hermes", "deepseek_r1")),
            (None, "llama4", "x/y", ("llama4_pythonic", None)),
            (None, "gpt_oss", "openai/gpt-oss-20b", ("openai", "openai_gptoss")),
            (None, "glm4_moe", "zai-org/GLM-4.5", ("glm45", None)),
            (None, "glm4_moe", "zai-org/GLM-4.7-Flash", ("glm47", None)),
            ("<｜tool▁calls▁begin｜><｜tool▁sep｜>", "deepseek_v3", "deepseek-ai/DeepSeek-V3.1", ("deepseek_v31", None)),
            ("x", "deepseek_v3", "deepseek-ai/DeepSeek-R1", ("deepseek_v3", "deepseek_r1")),
            (None, "granitemoehybrid", "ibm/x", ("granite4", None)),
            (None, "granite", "ibm-granite/granite-3.3-8b", ("granite", None)),
            (None, "granite", "ibm-granite/granite-4.0-h", ("granite4", None)),
        ]
        for template, model_type, repo, want in cases:
            with self.subTest(repo=repo, model_type=model_type, template=template):
                self.assertEqual(pick_parser(template, model_type, repo), want)


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="klass-hf-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.state = os.path.join(self.dir, "state.json")
        self.calls = os.path.join(self.dir, "calls.jsonl")
        with open(self.state, "w") as f:
            json.dump({"calls_file": self.calls}, f)
        self.server, self.base = fake_hf.serve(self.state)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        old = os.environ.get("KLASS_HF_BASE_URL")
        os.environ["KLASS_HF_BASE_URL"] = self.base
        self.addCleanup(lambda: os.environ.__setitem__("KLASS_HF_BASE_URL", old) if old else
                        os.environ.pop("KLASS_HF_BASE_URL", None))

    def _calls(self):
        with open(self.calls) as f:
            return [json.loads(line) for line in f]

    def test_base_url_follows_env(self):
        self.assertEqual(hf_check.base_url(), self.base)

    def test_check_qwen15(self):
        r = check("Qwen/Qwen2.5-1.5B-Instruct", None, min_context=29_620)
        self.assertEqual(r["short_sha"], "989aa79")
        self.assertEqual(r["sha"], "989aa7980e4cf806f80c7fef2b1adb7bc71aa306")
        self.assertEqual(r["max_context"], 32768)
        self.assertEqual(r["dtype"], "bfloat16")
        self.assertEqual(r["blocks"], [])
        self.assertEqual(r["parser"], "hermes")
        self.assertEqual(r["weights_bytes"], 3087467144)
        self.assertEqual((r["layers"], r["kv_heads"], r["head_dim"], r["attention_heads"]), (28, 2, 128, 12))
        self.assertEqual(r["kv_bytes_per_token"], 28_672)
        self.assertTrue(r["tools_in_template"])
        self.assertEqual(r["generation_defaults"]["top_k"], 20)
        self.assertEqual(r["license"], "apache-2.0")
        self.assertEqual(r["min_context"], 29_620)
        self.assertEqual(r["warnings"], [])

    def test_template_from_jinja_file_and_parser(self):
        r = check("Qwen/Qwen3-Coder-30B-A3B-Instruct", None, min_context=1000)
        self.assertEqual(r["parser"], "qwen3_xml")
        self.assertTrue(any(c["path"].endswith("/chat_template.jinja") for c in self._calls()))

    def test_blocks(self):
        def codes(repo, token=None):
            return [b["code"] if isinstance(b, dict) else b for b in check(repo, token, min_context=16_384)["blocks"]]

        self.assertEqual(codes("test/pickle-only"), ["no_safetensors"])
        self.assertEqual(codes("test/remote-code"), ["remote_code"])
        self.assertEqual(codes("test/short-context"), ["context_too_short"])
        self.assertEqual(codes("test/private"), ["token_needed"])
        self.assertEqual(codes("meta-llama/Llama-3.1-8B-Instruct", "fake-hf-token-0002"),
                         ["token_rejected", "gated_license"])
        self.assertEqual(codes("meta-llama/Llama-3.1-8B-Instruct"), ["token_needed"])
        self.assertEqual(codes("test/private", TOKEN), [])
        self.assertEqual(codes("meta-llama/Llama-3.1-8B-Instruct", TOKEN), [])

    def test_max_context_reads_vllms_keys_and_blocks_without_one(self):
        r = check("test/n-positions", None, min_context=1000)
        self.assertEqual(r["max_context"], 8192)
        self.assertEqual(r["blocks"], [])
        r = check("test/no-max-context", None, min_context=1000)
        self.assertIsNone(r["max_context"])
        self.assertEqual(r["blocks"], ["no_max_context"])

    def test_max_context_reads_every_key(self):
        for key in ("n_positions", "max_seq_len", "seq_length", "model_max_length", "max_sequence_length", "max_seq_length",
                    "seq_len", "max_target_positions"):
            self.assertEqual(hf_check.max_context_of({key: 4096}), 4096, key)
        self.assertIsNone(hf_check.max_context_of({}))

    def test_max_context_is_the_smallest_key(self):  # R-P4-18a: vLLM derives the smallest, whatever the order
        self.assertEqual(hf_check.max_context_of({"seq_len": 1, "n_positions": 2, "max_position_embeddings": 3}), 1)
        self.assertEqual(hf_check.max_context_of({"max_position_embeddings": 131072, "max_target_positions": 4096}), 4096)
        self.assertEqual(hf_check.max_context_of({"max_position_embeddings": 4096, "model_max_length": 1000000}), 4096)

    def test_max_context_reads_text_config_when_there_is_one(self):  # vLLM's hf_text_config
        self.assertEqual(hf_check.max_context_of({"text_config": {"n_positions": 5}, "max_position_embeddings": 9}), 5)
        self.assertEqual(hf_check.max_context_of({"text_config": {"n_positions": 9}, "max_position_embeddings": 5}), 9)
        self.assertIsNone(hf_check.max_context_of({"text_config": {}, "max_position_embeddings": 9}))
        self.assertEqual(hf_check.max_context_of({"text_config": None, "max_position_embeddings": 9}), 9)

    def test_max_context_keeps_only_positive_whole_numbers(self):
        self.assertIsNone(hf_check.max_context_of({"max_position_embeddings": "4096"}))
        self.assertIsNone(hf_check.max_context_of({"max_position_embeddings": True}))
        self.assertIsNone(hf_check.max_context_of({"max_position_embeddings": 0}))
        self.assertIsNone(hf_check.max_context_of({"max_position_embeddings": -1}))
        self.assertIsNone(hf_check.max_context_of({"max_position_embeddings": 4096.5}))
        self.assertIsNone(hf_check.max_context_of({"max_position_embeddings": float("inf")}))
        self.assertIsNone(hf_check.max_context_of({"max_position_embeddings": [4096]}))
        self.assertEqual(hf_check.max_context_of({"max_position_embeddings": 4096.0}), 4096)
        self.assertIsInstance(hf_check.max_context_of({"max_position_embeddings": 4096.0}), int)
        self.assertEqual(hf_check.max_context_of({"max_position_embeddings": "1", "seq_length": True, "n_positions": 2048}),
                         2048)
        self.assertEqual(hf_check.max_context_of({"rope_scaling": {"factor": 4.0}, "max_position_embeddings": 8192}), 8192)

    def test_an_odd_max_context_never_breaks_the_check(self):
        r = check("test/string-context", None, min_context=1000)
        self.assertIsNone(r["max_context"])
        self.assertEqual(r["blocks"], ["no_max_context"])
        r = check("test/float-context", None, min_context=1000)
        self.assertEqual(r["max_context"], 8192)
        self.assertIsInstance(r["max_context"], int)
        self.assertEqual(r["blocks"], [])
        r = check("test/two-lengths", None, min_context=1000)
        self.assertEqual(r["max_context"], 4096)
        self.assertEqual(r["blocks"], [])

    def test_no_config_is_a_block_not_an_error(self):
        r = check("test/adapter-only", None, min_context=1000)
        self.assertEqual(r["blocks"], ["no_config"])
        for k in ("max_context", "layers", "kv_heads", "head_dim", "attention_heads", "kv_bytes_per_token"):
            self.assertIsNone(r[k])

    def test_unknown_shape_block_and_kv_heads_fallback(self):
        r = check("test/no-layers", None, min_context=1000)
        self.assertIn("unknown_shape", r["blocks"])
        self.assertIsNone(r["layers"])
        self.assertEqual(r["attention_heads"], 8)
        r = check("test/no-kv-heads", None, min_context=1000)
        self.assertNotIn("unknown_shape", r["blocks"])
        self.assertEqual(r["kv_heads"], 8)

    def test_config_5xx_stays_unreachable(self):
        with self.assertRaises(CheckError) as cm:
            check("test/config-500", None, min_context=1000)
        self.assertEqual(cm.exception.code, "unreachable")

    def test_not_found_and_unreachable(self):
        with self.assertRaises(CheckError) as cm:
            check("test/nope", None, min_context=1)
        self.assertEqual(cm.exception.code, "not_found")
        with self.assertRaises(CheckError) as cm:
            check("test/nope", TOKEN, min_context=1)
        self.assertEqual(cm.exception.code, "not_found")
        os.environ["KLASS_HF_BASE_URL"] = "http://127.0.0.1:9"
        with self.assertRaises(CheckError) as cm:
            check("Qwen/Qwen2.5-1.5B-Instruct", None, min_context=1)
        self.assertEqual(cm.exception.code, "unreachable")

    def test_warnings(self):
        g = check("google/gemma-2-2b-it", None, min_context=1000)
        self.assertEqual(g["warnings"], ["template_no_tools", "no_parser"])
        self.assertEqual(g["blocks"], [])
        a = check("test/awq", None, min_context=1000)
        self.assertIn("quantized", a["warnings"])
        self.assertEqual(a["dtype"], "auto")
        self.assertEqual(a["quantization"], "awq")

    def test_token_only_sent_when_needed(self):
        check("Qwen/Qwen2.5-1.5B-Instruct", TOKEN, min_context=1000)
        mine = [c for c in self._calls() if "Qwen2.5-1.5B" in c["path"]]
        self.assertTrue(mine)
        self.assertTrue(all(c["auth"] == "" for c in mine))
        check("test/private", TOKEN, min_context=1000)
        priv = [c for c in self._calls() if "test/private" in c["path"]]
        self.assertTrue(any(c["auth"] == "Bearer " + TOKEN for c in priv))

    def test_download_bytes_leave_out_excluded_files(self):
        r = check("test/mixed-files", None, min_context=1000)
        self.assertEqual(r["download_bytes"], 400_000_000 + 700)
        self.assertEqual(r["weights_bytes"], 400_000_000)
        self.assertEqual(r["safetensors_files"], 1)


if __name__ == "__main__":
    unittest.main()
