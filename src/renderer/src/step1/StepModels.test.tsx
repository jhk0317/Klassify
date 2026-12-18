import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { mockKlass } from "../test-utils";
import { StepModels } from "./StepModels";

const EP = { id: "ep_1", label: "fake-good", call_method: "openai_compatible", base_url: "http://127.0.0.1:9/v1", model: "fake-good" };
const check = (n: number, key: string, over = {}) => ({
  n, key, status: "pass", kind: null, code: null, detail: null, raw: null, attempts: 1, seconds: 0.1, ...over,
});
const allPass = Array.from({ length: 9 }, (_, i) => check(i + 1, `k${i + 1}`));

function setup({ probes, expModels = (_calls: Array<[string, string, unknown]>) => [] as unknown[], endpoints = [] as unknown[] }:
  { probes: unknown[]; expModels?: (calls: Array<[string, string, unknown]>) => unknown[]; endpoints?: unknown[] }) {
  const queue = [...probes];
  const calls: Array<[string, string, unknown]> = [];
  const api = vi.fn(async (method: string, path: string, body?: unknown) => {
    calls.push([method, path, body]);
    if (path === "/v1/experiments/exp_x") return { status: 200, json: { id: "exp_x", name: "e", step: 1, models: expModels(calls) } };
    if (path === "/v1/endpoints") return { status: 200, json: { endpoints } };
    if (path === "/v1/probes/pr_1") return { status: 200, json: queue.length > 1 ? queue.shift() : queue[0] };
    if (path === "/v1/experiments/exp_x/models") return { status: 200, json: { id: "exp_x", models: expModels(calls) } };
    return { status: 200, json: {} };
  });
  const k = mockKlass({
    api,
    connectEndpoint: vi.fn(async () => ({ endpoint: EP, probe: { id: "pr_1", status: "running", result: null } })),
    secretStatus: vi.fn(async () => ({ openrouter: false, lambda: false, huggingface: false })),
  });
  return { k, calls };
}

async function connect() {
  fireEvent.change(screen.getByLabelText("주소"), { target: { value: EP.base_url } });
  fireEvent.change(screen.getByLabelText("모델 이름"), { target: { value: "fake-good" } });
  fireEvent.click(screen.getByRole("button", { name: "확인하고 추가" }));
}

const PASSED = { id: "pr_9", status: "done", result: { ok: true, passed: 9, total: 9, checks: allPass, warnings: [] } };
const FAILED = { id: "pr_1", status: "done", result: { ok: false, passed: 8, total: 9, warnings: [], checks: allPass.map((c) =>
  c.n === 4 ? check(4, "nested_object", { status: "fail", kind: "model_output", code: "format:missing closing brace", raw: "x", attempts: 3 }) : c) } };

describe("StepModels", () => {
  it("tabs are a tablist", async () => {
    setup({ probes: [] });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    expect(await screen.findByRole("tab", { name: "API로 연결" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tab", { name: "Hugging Face에서 서빙" })).toHaveAttribute("aria-selected", "false");
  });

  it("submit re-enables when any field changes after a check", async () => {
    setup({ probes: [FAILED] });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    await screen.findByRole("button", { name: "확인하고 추가" });
    await connect();
    const submit = () => screen.getByRole("button", { name: "확인하고 추가" });
    await screen.findByRole("button", { name: "확인 다시 돌리기" });
    expect(submit()).toBeDisabled();
    expect(screen.getByText("방금 이 값으로 확인했습니다. 값을 바꾸면 다시 누를 수 있습니다.")).toBeInTheDocument();
    for (const [label, original, next] of [["주소", EP.base_url, "http://127.0.0.1:9/v2"], ["모델 이름", "fake-good", "fake-bad"], ["API 키", "", "k"]]) {
      const input = screen.getByLabelText(label);
      fireEvent.change(input, { target: { value: next } });
      expect(submit()).toBeEnabled();
      expect(screen.queryByText(/방금 이 값으로 확인했습니다/)).not.toBeInTheDocument();
      fireEvent.change(input, { target: { value: original } });
      expect(submit()).toBeDisabled();
    }
    fireEvent.click(screen.getByRole("button", { name: "Anthropic" }));
    expect(submit()).toBeEnabled();
  });

  it("a passing check says the model was added and offers no add button", async () => {
    setup({
      probes: [{ id: "pr_1", status: "done", result: PASSED.result }],
      expModels: (seen) => (seen.some(([m, p]) => m === "POST" && p.endsWith("/models")) ? [{ ...EP, accepted_with_failure: false, probe: PASSED }] : []),
    });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    await screen.findByRole("button", { name: "확인하고 추가" });
    await connect();
    expect(await screen.findByText("9개 모두 통과해 이 실험에 추가했습니다.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "그대로 추가" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "확인 다시 돌리기" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "모델 추가" })).not.toBeInTheDocument();
  });

  it("does not say the model was added when the add fails", async () => {
    const { k } = setup({ probes: [{ id: "pr_1", status: "done", result: PASSED.result }] });
    const api = k.api as ReturnType<typeof vi.fn>;
    const base = api.getMockImplementation() as unknown as (m: string, p: string, b?: unknown) => Promise<unknown>;
    api.mockImplementation(async (m: string, p: string, b?: unknown) =>
      m === "POST" && p.endsWith("/models") ? { status: 500, json: { error: "boom" } } : base(m, p, b));
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    await screen.findByRole("button", { name: "확인하고 추가" });
    await connect();
    expect(await screen.findByRole("alert")).toHaveTextContent("이 실험에 추가하지 못했습니다. 다시 시도하세요.");
    expect(screen.queryByText("9개 모두 통과해 이 실험에 추가했습니다.")).not.toBeInTheDocument();
  });

  it("clears the add error when a later add succeeds", async () => {
    const { k } = setup({ probes: [FAILED] });
    const api = k.api as ReturnType<typeof vi.fn>;
    const base = api.getMockImplementation() as unknown as (m: string, p: string, b?: unknown) => Promise<unknown>;
    let failNext = true;
    api.mockImplementation(async (m: string, p: string, b?: unknown) => {
      if (m === "POST" && p.endsWith("/models") && failNext) { failNext = false; return { status: 500, json: { error: "boom" } }; }
      return base(m, p, b);
    });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    await screen.findByRole("button", { name: "확인하고 추가" });
    await connect();
    fireEvent.click(await screen.findByRole("button", { name: "그대로 추가" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("이 실험에 추가하지 못했습니다");
    fireEvent.click(screen.getByRole("button", { name: "그대로 추가" }));
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
  });

  it("says how many times a flaky check ran", async () => {
    setup({ probes: [FAILED] });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    await screen.findByRole("button", { name: "확인하고 추가" });
    await connect();
    expect(await screen.findByText("3번 돌림")).toBeInTheDocument();
    expect(screen.getAllByText(/번 돌림/)).toHaveLength(1);
  });

  it("earlier models show their last check", async () => {
    const other = { ...EP, id: "ep_2", label: "never", model: "never-checked", probe: null };
    setup({ probes: [], endpoints: [{ ...EP, id: "ep_1", model: "checked-one", probe: PASSED }, other] });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    const checked = (await screen.findByRole("button", { name: "checked-one 추가" })).closest("li") as HTMLElement;
    expect(within(checked).getByText("확인 통과 9/9")).toBeInTheDocument();
    const never = screen.getByRole("button", { name: "never-checked 추가" }).closest("li") as HTMLElement;
    expect(within(never).getByText("확인 기록 없음")).toBeInTheDocument();
    expect(screen.getByText("다른 실험에서 확인을 통과한 모델은 바로 들어오고, 아니면 확인부터 돌립니다.")).toBeInTheDocument();
  });

  it("long model ids keep a title with the full id", async () => {
    const id = "qwen2_5_72b_sft_v3_final_checkpoint_000123_" + "x".repeat(30);
    setup({ probes: [], expModels: () => [{ ...EP, model: id, accepted_with_failure: false, probe: null }] });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    const section = await screen.findByRole("region", { name: "이 실험의 모델" });
    expect(await within(section).findByText(id)).toHaveAttribute("title", id);
  });

  it("while a check runs, an earlier model's add button is disabled", async () => {
    const other = { ...EP, id: "ep_2", label: "other", model: "other-model", probe: null };
    setup({ probes: [{ id: "pr_1", status: "running", result: { checks: [] } }], endpoints: [other] });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    const add = await screen.findByRole("button", { name: "other-model 추가" });
    expect(add).toBeEnabled();
    await connect();
    await waitFor(() => expect(screen.getByRole("button", { name: "other-model 추가" })).toBeDisabled());
  });

  it("says so when there are no models yet", async () => {
    setup({ probes: [] });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    expect(await screen.findAllByText("아직 없습니다.")).toHaveLength(2);
  });

  it("pass flow adds model", async () => {
    const { calls } = setup({
      probes: [
        { id: "pr_1", status: "running", result: { checks: allPass.slice(0, 3) } },
        { id: "pr_1", status: "done", result: { ok: true, passed: 9, total: 9, checks: allPass, warnings: [] } },
      ],
      expModels: (seen) => (seen.some(([m, p]) => m === "POST" && p.endsWith("/models")) ? [{ ...EP, accepted_with_failure: false,
        probe: { id: "pr_1", status: "done", result: { ok: true, passed: 9, total: 9, checks: allPass, warnings: [] } } }] : []),
    });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    await screen.findByRole("button", { name: "확인하고 추가" });
    await connect();
    await waitFor(() =>
      expect(calls).toContainEqual(["POST", "/v1/experiments/exp_x/models", { endpoint_id: "ep_1", accepted_with_failure: false }]),
    );
    const section = await screen.findByRole("region", { name: "이 실험의 모델" });
    expect(await within(section).findByText("확인 통과 9/9")).toBeInTheDocument();
  });

  it("fail flow offers accept", async () => {
    const failed = allPass.map((c) =>
      c.n === 4 ? check(4, "nested_object", { status: "fail", kind: "model_output", code: "format:missing closing brace", raw: "<tool_call>{...</tool_call>" }) : c);
    const { calls } = setup({
      probes: [{ id: "pr_1", status: "done", result: { ok: false, passed: 8, total: 9, checks: failed, warnings: [] } }],
    });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    await screen.findByRole("button", { name: "확인하고 추가" });
    await connect();
    expect(await screen.findByText("닫는 괄호가 빠진 호출이 글자로 돌아왔습니다.")).toBeInTheDocument();
    expect(screen.getByText("이대로 추가하면 이런 실행은 작업 실패로 채점됩니다.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "확인 다시 돌리기" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "그대로 추가" }));
    await waitFor(() =>
      expect(calls).toContainEqual(["POST", "/v1/experiments/exp_x/models", { endpoint_id: "ep_1", accepted_with_failure: true }]),
    );
  });

  it("openrouter hides address and key input", async () => {
    setup({ probes: [] });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    fireEvent.click(await screen.findByRole("button", { name: "OpenRouter" }));
    expect(screen.queryByRole("textbox", { name: "주소" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("API 키", { selector: "input" })).not.toBeInTheDocument();
    expect(screen.getByRole("group", { name: "주소" })).toHaveTextContent("https://openrouter.ai/api/v1");
    expect(await screen.findByText("OpenRouter 키 없음")).toBeInTheDocument();
  });

  it("responses prefills default base", async () => {
    setup({ probes: [] });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    fireEvent.click(await screen.findByRole("button", { name: "OpenAI Responses" }));
    expect((screen.getByLabelText("주소") as HTMLInputElement).value).toBe("https://api.openai.com/v1");
    fireEvent.click(screen.getByRole("button", { name: "Anthropic" }));
    expect((screen.getByLabelText("주소") as HTMLInputElement).value).toBe("https://api.anthropic.com/v1");
  });

  it("says why Hugging Face serving cannot be used without a Lambda key", async () => {
    setup({ probes: [] });
    window.location.hash = "#/experiments/exp_x/1";
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    fireEvent.click(await screen.findByRole("tab", { name: "Hugging Face에서 서빙" }));
    expect(await screen.findByText("Lambda 키가 없어 지금은 쓸 수 없습니다.")).toBeInTheDocument();
    expect(screen.queryByText("이 기능은 다음 버전에서 열립니다.")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("저장소 이름")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("주소")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "설정에서 넣기" }));
    expect(window.location.hash).toBe("#/settings");
  });

  it("with a Lambda key, Hugging Face serving asks for a repository", async () => {
    setup({ probes: [] });
    (window.klass.secretStatus as ReturnType<typeof vi.fn>).mockResolvedValue({ openrouter: false, lambda: true, huggingface: false });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    fireEvent.click(await screen.findByRole("tab", { name: "Hugging Face에서 서빙" }));
    expect(await screen.findByLabelText("저장소 이름")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "점검" })).toBeInTheDocument();
    expect(screen.queryByText("이 기능은 다음 버전에서 열립니다.")).not.toBeInTheDocument();
    expect(screen.queryByText("Lambda 키가 없어 지금은 쓸 수 없습니다.")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "API로 연결" }));
    expect(screen.getByLabelText("주소")).toBeInTheDocument();
  });

  function listReturns(k: ReturnType<typeof mockKlass>, get: () => unknown) {
    const api = k.api as ReturnType<typeof vi.fn>;
    const base = api.getMockImplementation() as unknown as (m: string, p: string, b?: unknown) => Promise<unknown>;
    api.mockImplementation(async (method: string, path: string, body?: unknown) =>
      path === "/v1/models/list" ? get() : base(method, path, body));
  }
  const MODELS = { status: 200, json: { models: [
    { id: "qwen/qwen3.8-27b", context_length: 1024000 },
    { id: "qwen/qwen3.8-9b", context_length: 262144 },
    { id: "upstage/solar-pro4", context_length: 524288 },
  ] } };

  it("lists models under their makers and fills the name on a click", async () => {
    const { k } = setup({ probes: [] });
    listReturns(k, () => MODELS);
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    fireEvent.click(await screen.findByRole("button", { name: "OpenRouter" }));
    fireEvent.click(screen.getByRole("button", { name: "목록 불러오기" }));
    const picker = await screen.findByRole("listbox", { name: "모델 목록" });
    const qwen = within(picker).getByRole("group", { name: "qwen" });
    expect(within(qwen).getByText("2개")).toBeInTheDocument();
    expect(within(picker).getByRole("group", { name: "upstage" })).toBeInTheDocument();
    expect(screen.queryByText(/개를 불러왔습니다/)).not.toBeInTheDocument();
    fireEvent.click(within(qwen).getByRole("option", { name: /qwen3\.8-27b/ }));
    expect((screen.getByLabelText("모델 이름") as HTMLInputElement).value).toBe("qwen/qwen3.8-27b");
    expect(screen.queryByRole("listbox", { name: "모델 목록" })).not.toBeInTheDocument();
  });

  it("narrows the list with the search box", async () => {
    const { k } = setup({ probes: [] });
    listReturns(k, () => MODELS);
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    fireEvent.click(await screen.findByRole("button", { name: "OpenRouter" }));
    fireEvent.click(screen.getByRole("button", { name: "목록 불러오기" }));
    fireEvent.change(await screen.findByLabelText("모델 찾기"), { target: { value: "solar" } });
    const picker = screen.getByRole("listbox", { name: "모델 목록" });
    expect(within(picker).queryByRole("group", { name: "qwen" })).not.toBeInTheDocument();
    expect(within(picker).getByRole("option", { name: /solar-pro4/ })).toBeInTheDocument();
  });

  it("says so in the list when no model came back", async () => {
    const { k } = setup({ probes: [] });
    listReturns(k, () => ({ status: 200, json: { models: [] } }));
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    fireEvent.click(await screen.findByRole("button", { name: "OpenRouter" }));
    fireEvent.click(screen.getByRole("button", { name: "목록 불러오기" }));
    expect(await screen.findByText("불러온 모델이 없습니다.")).toBeInTheDocument();
  });

  it("official conditions line", async () => {
    setup({ probes: [] });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    for (const t of ["공식 조건", "temperature 0", "최대 16단계", "시도 1회"]) {
      expect(await screen.findByText(t)).toBeInTheDocument();
    }
  });

  describe("Lambda models", () => {
    const lam = (over: Record<string, unknown> = {}) => ({
      ...EP, id: "ep_l", label: "tiny-chat", model: "acme/tiny-chat", accepted_with_failure: false, probe: null, ran: false,
      lambda: { repo: "acme/tiny-chat", revision: "989aa79c", vllm_version: "0.35.0", tool_call_parser: "hermes", parser_auto: true,
        reasoning_parser: null, dtype: "bfloat16", max_model_len: 32768, max_model_len_reduced: false, quantization: null,
        state: "ready", gpu: "A6000", price_cents_per_hour: 80, idle_ends_at: null, prep_seconds: 675, median_seconds: 2, ...over },
    });

    it("ModelColumn shows Lambda price and state", async () => {
      setup({ probes: [], expModels: () => [lam()] });
      render(<StepModels experimentId="exp_x" pollMs={5} />);
      expect(await screen.findByText("Lambda A6000 시간당 $0.80")).toBeInTheDocument();
      expect(screen.getByText("켜짐")).toBeInTheDocument();
    });

    it("says each state in the words of the billing pill", async () => {
      const ends = new Date(Date.now() + 9 * 60_000 + 30_000).toISOString();
      for (const [over, word] of [
        [{ state: "preparing" }, "준비 중"], [{ state: "idle", idle_ends_at: ends }, "쉬는 중(10분 뒤 종료)"],
        [{ state: "lost" }, "연결 끊김"], [{ state: "failed" }, "실패"],
        [{ state: "off", gpu: null, price_cents_per_hour: null }, "꺼짐"],
      ] as Array<[Record<string, unknown>, string]>) {
        setup({ probes: [], expModels: () => [lam(over)] });
        const r = render(<StepModels experimentId="exp_x" pollMs={5} />);
        expect(await screen.findByText(word)).toBeInTheDocument();
        r.unmount();
      }
    });

    it("an off model shows only Lambda and the state", async () => {
      setup({ probes: [], expModels: () => [lam({ state: "off", gpu: null, price_cents_per_hour: null })] });
      render(<StepModels experimentId="exp_x" pollMs={5} />);
      expect(await screen.findByText("Lambda")).toBeInTheDocument();
      expect(screen.getByText("꺼짐")).toBeInTheDocument();
    });
  });
});
