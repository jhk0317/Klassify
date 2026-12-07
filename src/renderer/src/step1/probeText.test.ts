import { CHECK_TITLES, consequence, probeText, warningText } from "./probeText";

describe("probeText", () => {
  it.each([
    ["connection", "http_401", null, "인증에 실패했습니다(401). API 키를 확인하세요."],
    ["connection", "http_403", null, "접근이 거부되었습니다(403). 키의 권한을 확인하세요."],
    ["connection", "http_404", null, "주소나 모델 이름을 찾지 못했습니다(404)."],
    ["connection", "timeout", "600", "응답이 600초 안에 오지 않았습니다."],
    ["connection", "network", "x", "서버에 연결하지 못했습니다. 주소와 서버 상태를 확인하세요."],
    ["server_config", "vllm_auto_tool_choice", null, "서버가 도구 호출을 켜지 않았습니다. vLLM은 --enable-auto-tool-choice와 --tool-call-parser를 함께 주세요."],
    ["server_config", "ollama_no_tools", null, "이 모델은 Ollama에서 도구 호출을 지원하지 않습니다."],
    ["server_config", "parser_miss", null, "호출이 글자로 돌아왔지만 JSON은 올바릅니다. 서버의 tool-call parser 설정을 확인하세요."],
    ["server_config", "context_too_small", "30000>8192", "모델 컨텍스트가 세트의 가장 긴 요청보다 작습니다."],
    ["model_output", "format:missing closing brace", null, "닫는 괄호가 빠진 호출이 글자로 돌아왔습니다."],
    ["model_output", "format:unterminated string", null, "끝나지 않은 문자열 때문에 호출이 글자로 돌아왔습니다."],
    ["model_output", "schema_invalid", "$.cc", "인자가 스키마에 맞지 않습니다: $.cc"],
    ["model_output", "value_mismatch", "$.document_ref", "인자 값이 바뀌었습니다: $.document_ref"],
    ["model_output", "no_call", null, "도구를 부르지 않았습니다."],
    ["model_output", "wrong_tool", "send_email", "다른 도구를 불렀습니다."],
    ["model_output", "wrong_count", "2", "호출 수가 다릅니다."],
    ["model_output", "missing_filename", null, "도구 결과를 받은 뒤 답에 파일 이름이 없습니다."],
    ["model_output", "truncated", "check 2", "check 2에서 토큰 한도에 걸려 끝났습니다."],
  ])("%s %s", (kind, code, detail, text) => {
    expect(probeText(kind as never, code, detail)).toBe(text);
  });

  it("falls back for an unknown code", () => {
    expect(probeText("connection", "brand_new", null)).toBe("확인하지 못했습니다: brand_new");
  });

  it("words the consequences and the nine titles", () => {
    expect(consequence("model_output")).toBe("이대로 추가하면 이런 실행은 작업 실패로 채점됩니다.");
    expect(consequence("server_config")).toBe("서버 설정을 고친 뒤 다시 확인하세요.");
    expect(consequence("connection")).toBe("연결을 고친 뒤 다시 확인하세요.");
    expect(CHECK_TITLES).toHaveLength(9);
    expect(CHECK_TITLES[3]).toBe("중첩된 객체를 그대로 보낸다");
  });

  it("words warnings", () => {
    expect(warningText({ code: "nondeterministic", detail: "nested_object" })).toContain("같은 입력에 다른 호출");
  });
});
