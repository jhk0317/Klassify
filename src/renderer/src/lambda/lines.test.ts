import ko from "../copy/ko";
import { ctxK, dollars, hoursMinutes, pathLine, reasonText, serverLine } from "./lines";

const cfg = { vllm_version: "0.35.0", tool_call_parser: "hermes", dtype: "bfloat16", max_model_len: 32768 };

describe("lambda lines", () => {
  it("formats dollars from cents", () => {
    expect(dollars(109)).toBe("$1.09");
    expect(dollars(1002.8)).toBe("$10.03");
  });
  it("formats a context length", () => {
    expect(ctxK(32768)).toBe("32k");
    expect(ctxK(131072)).toBe("128k");
  });
  it("writes the server line, with bf16 and the words for no parser", () => {
    expect(serverLine(cfg)).toBe("vLLM 0.35.0 hermes bf16 32k");
    expect(serverLine({ ...cfg, tool_call_parser: null })).toBe(`vLLM 0.35.0 ${ko.lambda.noParser} bf16 32k`);
  });
  it("writes the path line, with several GPUs joined", () => {
    const s = { ...cfg, gpu: "A6000", revision: "989aa79c0ffee" };
    expect(pathLine(s)).toBe("Lambda vLLM 0.35.0 hermes bf16 A6000 rev 989aa79");
    expect(pathLine({ ...s, gpu: ["A6000", "H100"] })).toBe("Lambda vLLM 0.35.0 hermes bf16 A6000, H100 rev 989aa79");
  });
  it("writes hours and minutes", () => {
    expect(hoursMinutes(552)).toBe("9시간 12분");
    expect(hoursMinutes(45)).toBe("45분");
    expect(hoursMinutes(120)).toBe("2시간");
  });
  it("has the seven steps", () => {
    expect(ko.lambda.steps).toEqual(["인스턴스 만들기", "부팅", "SSH 연결", "서버 준비", "가중치 내려받기", "vLLM 시작", "도구 호출 확인"]);
  });
  it("keeps the ruled copy word for word", () => {
    expect(ko.lambda.reasons.no_config).toBe("config.json이 없어 띄울 수 없습니다. 어댑터만 있는 저장소일 수 있습니다.");
    expect(ko.lambda.reasons.unknown_shape).toBe("config.json에서 모델 구조(층 수와 head 수)를 읽지 못해 GPU에 들어가는지 알 수 없습니다.");
    expect(ko.lambda.reasons.no_max_context).toBe("config.json에 최대 컨텍스트가 없어 띄울 수 없습니다.");
    expect(ko.lambda.repo.gatedHint).toBe("이 토큰의 계정에서 모델 라이선스를 수락했는지 확인하세요");
  });
  it("says a failed terminate may still bill and points to the Lambda dashboard", () => {
    expect(reasonText("terminate_failed")).toMatch(/요금이 계속 붙을 수/);
    expect(reasonText("terminate_failed")).toMatch(/Lambda 대시보드/);
  });
  it("falls back for a code it does not know", () => {
    expect(reasonText("no_such_code")).toBe(ko.lambda.unknownReason);
    expect(reasonText(null)).toBe(ko.lambda.unknownReason);
  });

  // Enumerated from the engine (see the task report for the source of each code).
  const CODES = [
    // hf_check.py blocks, warnings, fit why, check errors
    "no_safetensors", "token_needed", "token_rejected", "gated_license", "no_config", "remote_code", "context_too_short", "unknown_shape",
    "template_no_tools", "no_parser", "quantized", "too_big", "heads_split", "no_bf16", "not_found", "unreachable",
    // lambda_api.py LambdaError codes (_code_for, _request, _once)
    "key_rejected", "no_capacity", "quota", "rate_limited", "lambda_error",
    // lambda_ssh.py SshError codes (tunnel_failed; ssh_failed and host_key_mismatch are below)
    "tunnel_failed",
    // lambda_manager.py _StepFail codes
    "download_failed", "driver_too_old", "error", "gone", "hf_token_missing", "host_key_mismatch", "interrupted", "lambda_key_missing",
    "probe_failed", "pull_failed", "server_changed", "ssh_failed", "stalled", "token_left", "vllm_failed", "vllm_key_missing", "watchdog_failed",
    // lambda_manager.py end reasons and notice kinds
    "user", "stopped", "quit", "sleep", "idle", "kept_while_closed", "orphan", "terminated_pending", "watchdog_ended", "replaced",
    // routes_lambda.py and the manager's ValueError refusals
    "no_max_context", "repo_required", "check_first", "max_model_len_required", "context_too_long", "instance_type_required", "region_required",
    "bad_instance_type", "bad_purpose", "bad_action", "bad_event", "bad_setting", "not_lambda", "not_failed", "serving_live", "stopping",
    "endpoint_not_found", "serving_not_found", "notice_not_found", "instance_not_found", "terminate_failed",
  ];
  it("has copy for every engine reason code", () => {
    for (const code of CODES) {
      expect(ko.lambda.reasons[code], code).toBeTruthy();
      expect(reasonText(code), code).not.toBe(ko.lambda.unknownReason);
    }
    expect(new Set(CODES).size).toBe(CODES.length);
  });
});
