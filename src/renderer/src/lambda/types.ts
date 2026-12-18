// The shapes of the engine's /v1/lambda payloads: LambdaManager.status() and view() in engine/klass_app/lambda_manager.py,
// hf_check.check() and fit() in hf_check.py, and routes_lambda.py. No payload carries an IP, a host key or a key.

export type ServingState =
  | "launching" | "booting" | "connecting" | "preparing" | "downloading" | "starting" | "checking"
  | "ready" | "failed" | "stalled" | "lost" | "unknown" | "terminating" | "ended";

export interface ServingStep {
  n: number;
  status: "wait" | "run" | "done" | "fail";
  seconds: number | null;
  detail: Record<string, unknown> | null;
}

export interface ServingView {
  id: string;
  endpoint_id: string;
  repo: string | null;
  instance_type: string;
  gpu: string | null;
  gpus: number;
  region: string;
  price_cents_per_hour: number;
  state: ServingState;
  step: number;
  steps: ServingStep[];
  reason: string | null;
  billable: boolean;
  spent_cents: number;
  first_healthy: string | null;
  idle_ends_at: string | null;
  kept_for_paused: boolean;
  in_use: boolean;
  probe_id: string | null;
  download: { bytes: number | null; total: number | null } | null;
  log_tail: string | null;
}

export interface LambdaSettings {
  idle_minutes: 10 | 20 | 60 | null;
  quit_with_runs: "keep" | "terminate";
  watchdog: boolean;
  watchdog_hours: 6 | 12 | 24 | 48 | null;
}
export type LambdaSettingsPatch = Partial<LambdaSettings>;

export interface LambdaNotice {
  id: string;
  kind: string;
  serving_id: string | null;
  instance_id: string | null;
  instance_type: string | null;
  gpu: string | null;
  price_cents_per_hour: number | null;
  minutes_closed: number | null;
  spent_closed_cents: number | null;
  spent_total_cents: number | null;
  hours_limit: number | null;
}

export interface LambdaBilling {
  count: number;
  cents_per_hour: number;
  spent_cents: number;
  gpu: string | null;
  idle_ends_at: string | null;
  kept_for_paused: boolean;
  unknown: boolean;
}

export interface LambdaStatus {
  key: boolean;
  hf_token: boolean;
  lambda: "no_key" | "ok" | "unreachable" | "key_rejected" | "blocked";
  api: string;
  ssh: string;
  ssh_fingerprint: string | null;
  settings: LambdaSettings;
  servings: ServingView[];
  billing: LambdaBilling | null;
  notices: LambdaNotice[];
}

/** POST /v1/lambda/check: what the Hugging Face check found (hf_check.check). */
export interface HfCheck {
  repo: string;
  sha: string | null;
  short_sha: string | null;
  private: boolean;
  gated: boolean | string;
  license: string | null;
  files: Array<{ name: string; size: number }>;
  weights_bytes: number;
  download_bytes: number;
  safetensors_files: number;
  params: Record<string, number>;
  dtype: "bfloat16" | "auto" | null;
  quantization: string | null;
  architectures: string[];
  model_type: string | null;
  max_context: number | null;
  layers: number | null;
  kv_heads: number | null;
  head_dim: number | null;
  attention_heads: number | null;
  kv_bytes_per_token: number | null;
  tools_in_template: boolean;
  parser: string | null;
  reasoning_parser: string | null;
  generation_defaults: Record<string, unknown>;
  blocks: string[];
  warnings: string[];
  min_context: number;
}

export type Fit = "fits" | "tight" | "no";

/** One row of GET /v1/lambda/types: Lambda's type with whether the model fits it. */
export interface LambdaType {
  name: string;
  description: string;
  gpu: string | null;
  gpus: number;
  gpu_memory_gb: number | null;
  bf16: boolean;
  arch: string;
  price_cents_per_hour: number | null;
  regions: string[];
  fit: Fit;
  why: string | null;
  prep_seconds: number;
  default: boolean;
}
export interface LambdaTypes { types: LambdaType[]; fetched_at: string }

/** What `serverLine` and `pathLine` read: the engine's stored endpoint config (and, for the path, the revision and GPUs). */
export interface ServerConfig {
  vllm_version: string;
  tool_call_parser: string | null;
  dtype: string | null;
  max_model_len: number;
}

/** An experiment model's `lambda` (routes_lambda.model_info): its server config and the state of its serving. Null for a model not on Lambda. */
export interface ModelLambda extends ServerConfig {
  repo: string;
  revision: string;
  parser_auto: boolean;
  reasoning_parser: string | null;
  max_model_len_reduced: boolean;
  quantization: string | null;
  state: "off" | "preparing" | "ready" | "idle" | "lost" | "failed";
  gpu: string | null;
  price_cents_per_hour: number | null;
  idle_ends_at: string | null;
  prep_seconds: number;
  median_seconds: number | null;
}

/** One entry of the run view's `lambda_prep`: a Lambda endpoint of the batch whose GPU server is not ready. */
export interface LambdaPrep {
  endpoint_id: string;
  label: string | null;
  serving_id: string | null;
  state: string | null;
  step: number | null;
  reason: string | null;
}

/** The scorecard model's `serving` (scorecard_view._serving). */
export interface ScorecardServing extends ServerConfig {
  parser_auto: boolean;
  revision: string;
  max_model_len_reduced: boolean;
  gpus: string[];
}
