// The words for probe-1's results. Codes come from engine/klass_app/probe.py; the engine never sends prose.
type Kind = "connection" | "server_config" | "model_output" | null;

export const CHECK_TITLES = [
  "응답이 온다",
  "벤치마크 요청을 받는다",
  "도구를 하나 부른다",
  "중첩된 객체를 그대로 보낸다",
  "둘 중 하나 인자를 지킨다",
  "한글과 특수문자를 그대로 보낸다",
  "한 턴에 여러 호출",
  "결과를 받고 이어서 답한다",
  "한도에 걸리지 않고 끝난다",
];

const FORMAT_KINDS: Record<string, string> = {
  "unterminated string": "끝나지 않은 문자열",
  "unquoted tool name": "따옴표 없는 도구 이름",
  "nested name object": "이름 자리에 객체",
  "extra data after the call": "호출 뒤에 남는 글자",
  "invalid JSON": "올바르지 않은 JSON",
  "no tool name": "도구 이름 없음",
  "unclosed tag": "닫히지 않은 태그",
};

const TEXT: Record<string, (d: string) => string> = {
  http_401: () => "인증에 실패했습니다(401). API 키를 확인하세요.",
  http_403: () => "접근이 거부되었습니다(403). 키의 권한을 확인하세요.",
  http_404: () => "주소나 모델 이름을 찾지 못했습니다(404).",
  http_4xx: (d) => `요청이 거부되었습니다: ${d}`,
  http_5xx: (d) => `서버 오류가 났습니다: ${d}`,
  timeout: (d) => `응답이 ${d}초 안에 오지 않았습니다.`,
  network: () => "서버에 연결하지 못했습니다. 주소와 서버 상태를 확인하세요.",
  vllm_auto_tool_choice: () => "서버가 도구 호출을 켜지 않았습니다. vLLM은 --enable-auto-tool-choice와 --tool-call-parser를 함께 주세요.",
  ollama_no_tools: () => "이 모델은 Ollama에서 도구 호출을 지원하지 않습니다.",
  parser_miss: () => "호출이 글자로 돌아왔지만 JSON은 올바릅니다. 서버의 tool-call parser 설정을 확인하세요.",
  context_too_small: () => "모델 컨텍스트가 세트의 가장 긴 요청보다 작습니다.",
  bad_response: () => "서버 응답 형식이 올바르지 않습니다.",
  "format:missing closing brace": () => "닫는 괄호가 빠진 호출이 글자로 돌아왔습니다.",
  schema_invalid: (d) => `인자가 스키마에 맞지 않습니다: ${d}`,
  value_mismatch: (d) => `인자 값이 바뀌었습니다: ${d}`,
  no_call: () => "도구를 부르지 않았습니다.",
  wrong_tool: () => "다른 도구를 불렀습니다.",
  wrong_count: () => "호출 수가 다릅니다.",
  missing_filename: () => "도구 결과를 받은 뒤 답에 파일 이름이 없습니다.",
  empty_answer: () => "답이 비어 있습니다.",
  truncated: (d) => `${d}에서 토큰 한도에 걸려 끝났습니다.`,
  openrouter_key_missing: () => "OpenRouter 키가 없습니다. 설정에서 넣은 뒤 다시 확인하세요.",
  error: (d) => `확인 중 오류가 났습니다: ${d}`,
};

export function probeText(_kind: Kind, code: string, detail: string | null): string {
  const d = detail ?? "";
  if (TEXT[code]) return TEXT[code](d);
  if (code.startsWith("format:") && FORMAT_KINDS[code.slice(7)]) {
    return `${FORMAT_KINDS[code.slice(7)]} 때문에 호출이 글자로 돌아왔습니다.`;
  }
  return `확인하지 못했습니다: ${code}`;
}

export function consequence(kind: Kind): string {
  if (kind === "model_output") return "이대로 추가하면 이런 실행은 작업 실패로 채점됩니다.";
  if (kind === "server_config") return "서버 설정을 고친 뒤 다시 확인하세요.";
  return "연결을 고친 뒤 다시 확인하세요.";
}

export function warningText(w: { code: string; detail: string }): string {
  switch (w.code) {
    case "usage_missing": return "토큰 사용량을 보고하지 않아 비용과 컨텍스트를 계산할 수 없습니다.";
    case "nondeterministic": return `같은 입력에 다른 호출이 나왔습니다(${w.detail}).`;
    case "slow": return `응답이 느립니다. 중간값 ${w.detail}초.`;
    case "not_sent": return `보내지 않은 파라미터: ${w.detail}`;
    case "context_unknown": return "컨텍스트 길이를 알 수 없어 그 부분은 확인하지 못했습니다.";
    default: return w.code;
  }
}
