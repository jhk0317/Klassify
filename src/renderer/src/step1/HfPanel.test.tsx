import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { LambdaStatusProvider } from "../lambda/LambdaStatus";
import type { HfCheck, LambdaType, ServingStep, ServingView } from "../lambda/types";
import { mockKlass } from "../test-utils";
import { HfPanel } from "./HfPanel";
import { StepModels } from "./StepModels";

const SHA = "989aa79c0ffee0123456789abcdef0123456789a";
const CHECK: HfCheck = {
  repo: "acme/tiny-chat", sha: SHA, short_sha: "989aa79", private: false, gated: false, license: "apache-2.0",
  files: [], weights_bytes: 3.1e9, download_bytes: 3.1e9, safetensors_files: 2, params: { BF16: 1.5e9 }, dtype: "bfloat16",
  quantization: null, architectures: ["Qwen2ForCausalLM"], model_type: "qwen2", max_context: 32768, layers: 28, kv_heads: 2,
  head_dim: 128, attention_heads: 12, kv_bytes_per_token: 57344, tools_in_template: true, parser: "hermes", reasoning_parser: null,
  generation_defaults: {}, blocks: [], warnings: [], min_context: 12000,
};
const type = (over: Partial<LambdaType>): LambdaType => ({
  name: "gpu_1x_a6000", description: "1x RTX A6000 (48 GB)", gpu: "A6000", gpus: 1, gpu_memory_gb: 48, bf16: true, arch: "x86_64",
  price_cents_per_hour: 109, regions: ["us-west-1", "us-east-1"], fit: "fits", why: null, prep_seconds: 700, default: true, ...over,
});
const TYPES = {
  types: [
    type({}),
    type({ name: "gpu_1x_h100_pcie", gpu: "H100", gpu_memory_gb: 80, price_cents_per_hour: 249, regions: [], default: false, fit: "tight" }),
    type({ name: "gpu_1x_a10", gpu: "A10", gpu_memory_gb: 24, price_cents_per_hour: 75, regions: ["us-west-1"], default: false, fit: "no", why: "too_big" }),
  ],
  fetched_at: "2026-12-18T00:00:00Z",
};
const steps = (...status: ServingStep["status"][]): ServingStep[] =>
  Array.from({ length: 7 }, (_, i) => ({ n: i + 1, status: status[i] ?? "wait", seconds: status[i] === "done" ? 12 : null, detail: null }));
const serving = (over: Partial<ServingView> = {}): ServingView => ({
  id: "sv_1", endpoint_id: "ep_l1", repo: "acme/tiny-chat", instance_type: "gpu_1x_a6000", gpu: "A6000", gpus: 1, region: "us-west-1",
  price_cents_per_hour: 109, state: "downloading", step: 5, steps: steps("done", "done", "done", "done", "run"), reason: null,
  billable: true, spent_cents: 0, first_healthy: null, idle_ends_at: null, kept_for_paused: false, in_use: false, probe_id: null,
  download: null, log_tail: null, ...over,
});
const ENDPOINT = { id: "ep_l1", label: "acme/tiny-chat", call_method: "openai_compatible", base_url: "http://127.0.0.1:41000/v1", model: "acme/tiny-chat" };

interface Setup { types?: () => unknown; check?: HfCheck | { error: string; status: number }; start?: unknown; status?: () => unknown; probe?: unknown }
function setup(o: Setup = {}) {
  const api = vi.fn(async (method: string, path: string, _body?: unknown): Promise<{ status: number; json: unknown }> => {
    if (path === "/v1/lambda/check") {
      const c = o.check ?? CHECK;
      return "error" in c ? { status: c.status, json: { error: c.error } } : { status: 200, json: c };
    }
    if (path.startsWith("/v1/lambda/types")) return { status: 200, json: o.types?.() ?? TYPES };
    if (path === "/v1/lambda") return { status: 200, json: o.status?.() ?? { servings: [] } };
    if (path === "/v1/lambda/servings/sv_1/retry") return { status: 200, json: serving({ state: "preparing", steps: steps("done", "done", "done", "run") }) };
    if (method === "DELETE" && path === "/v1/lambda/servings/sv_1") return { status: 200, json: { serving: serving({ state: "ended" }) } };
    if (path === "/v1/probes/pr_9") return { status: 200, json: o.probe ?? { id: "pr_9", endpoint_id: "ep_l1", status: "running", result: null } };
    if (path === "/v1/experiments/exp_x") return { status: 200, json: { id: "exp_x", name: "e", step: 1, models: [] } };
    if (path === "/v1/endpoints") return { status: 200, json: { endpoints: [] } };
    return { status: 200, json: {} };
  });
  const lambdaStart = vi.fn(async () => o.start ?? { endpoint: ENDPOINT, serving: serving({ state: "launching", steps: steps("run") }) });
  const k = mockKlass({ api, lambdaStart, secretStatus: vi.fn(async () => ({ openrouter: false, lambda: true, huggingface: false })) });
  return { k, api, lambdaStart };
}
const calls = (api: ReturnType<typeof vi.fn>, method: string, prefix: string) =>
  api.mock.calls.filter((c) => c[0] === method && String(c[1]).startsWith(prefix));

async function check(repo = "acme/tiny-chat") {
  fireEvent.change(await screen.findByLabelText("저장소 이름"), { target: { value: repo } });
  fireEvent.click(screen.getByRole("button", { name: "점검" }));
}
async function launch() {
  await check();
  await screen.findByRole("button", { name: "띄우고 확인" });
  await waitFor(() => expect(screen.getByRole("radio", { name: /gpu_1x_a6000/ })).toBeChecked());
  fireEvent.click(screen.getByRole("button", { name: "띄우고 확인" }));
}

describe("HfPanel", () => {
  afterEach(() => vi.useRealTimers());

  it("checks a repository and shows rev and parser", async () => {
    const { api } = setup();
    render(<HfPanel onProbe={vi.fn()} />);
    await check();
    expect(await screen.findByText("rev 989aa79")).toBeInTheDocument();
    const found = within(screen.getByRole("region", { name: "점검 결과" }));
    expect(found.getByText("hermes")).toBeInTheDocument();
    expect(found.getByText("3.1 GB")).toBeInTheDocument();
    expect(found.getByText("chat template 도구 처리")).toBeInTheDocument();
    expect(found.getByText("32,768 토큰")).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "hermes, 자동으로 고름" })).toBeInTheDocument();
    expect(calls(api, "POST", "/v1/lambda/check")[0][2]).toEqual({ repo: "acme/tiny-chat" });
  });

  it("disables GPUs that do not fit and preselects the default", async () => {
    setup();
    render(<HfPanel onProbe={vi.fn()} />);
    await check();
    const a6000 = await screen.findByRole("radio", { name: /gpu_1x_a6000/ });
    await waitFor(() => expect(a6000).toBeChecked());
    expect(screen.getByRole("radio", { name: /gpu_1x_a10/ })).toBeDisabled();
    expect(screen.getByRole("radio", { name: /gpu_1x_h100_pcie/ })).toBeDisabled(); // fits, but no region has stock
    expect(a6000).toBeEnabled();
    expect(screen.getByText("$1.09")).toBeInTheDocument();
    expect(screen.getAllByText("약 12분")).toHaveLength(3);
  });

  it("shows a block in the signal colour and no launch button", async () => {
    setup({ check: { ...CHECK, blocks: ["no_config"], sha: SHA } });
    render(<HfPanel onProbe={vi.fn()} />);
    await check();
    const text = await screen.findByText("config.json이 없어 띄울 수 없습니다. 어댑터만 있는 저장소일 수 있습니다.");
    expect(text).toHaveClass("sig");
    expect(screen.queryByRole("button", { name: "띄우고 확인" })).not.toBeInTheDocument();
    expect(screen.queryByRole("radio")).not.toBeInTheDocument();
  });

  it("a gated license block says to accept the license", async () => {
    setup({ check: { ...CHECK, gated: true, blocks: ["token_rejected", "gated_license"] } });
    render(<HfPanel onProbe={vi.fn()} />);
    await check();
    expect(await screen.findByText("이 토큰의 계정에서 모델 라이선스를 수락했는지 확인하세요")).toBeInTheDocument();
  });

  it("a failed check says why", async () => {
    setup({ check: { error: "not_found", status: 404 } });
    render(<HfPanel onProbe={vi.fn()} />);
    await check("nobody/none");
    expect(await screen.findByRole("alert")).toHaveTextContent("저장소를 찾을 수 없습니다.");
  });

  it("launch calls lambdaStart with the chosen type and region", async () => {
    const { lambdaStart } = setup();
    render(<HfPanel onProbe={vi.fn()} />);
    expect(screen.queryByText(/누르면 바로 과금이 시작됩니다/)).not.toBeInTheDocument();
    await check();
    await screen.findByRole("button", { name: "띄우고 확인" });
    await waitFor(() => expect(screen.getByRole("radio", { name: /gpu_1x_a6000/ })).toBeChecked());
    expect(screen.getByText("누르면 바로 과금이 시작됩니다. 1× A6000 48 GB, 시간당 $1.09")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("지역"), { target: { value: "us-east-1" } });
    fireEvent.click(screen.getByRole("button", { name: "띄우고 확인" }));
    await waitFor(() => expect(lambdaStart).toHaveBeenCalledTimes(1));
    expect(lambdaStart).toHaveBeenCalledWith({
      repo: "acme/tiny-chat", revision: SHA, max_model_len: 32768, tool_call_parser: "hermes", parser_auto: true,
      reasoning_parser: null, instance_type: "gpu_1x_a6000", region: "us-east-1",
    });
  });

  it("a GPU whose memory the engine could not read says so and is never chosen (I2)", async () => {
    setup({
      types: () => ({
        ...TYPES,
        types: [...TYPES.types, type({ name: "gpu_1x_mystery", gpu: "Mystery", gpu_memory_gb: null, default: false, fit: "no", why: "unknown_memory" })],
      }),
    });
    render(<HfPanel onProbe={vi.fn()} />);
    await check();
    const odd = await screen.findByRole("radio", { name: /gpu_1x_mystery/ });
    expect(odd).toBeDisabled();
    const row = within(odd.closest("tr") as HTMLElement);
    expect(row.getByText("이 GPU의 메모리를 알 수 없어 고를 수 없습니다.")).toBeInTheDocument();
    expect(row.getByText("1× GPU")).toBeInTheDocument();
    expect(screen.queryByText(/null/)).not.toBeInTheDocument();
  });

  it("the bill line of a chosen type without a memory size leaves the size out (M3)", async () => {
    setup({ types: () => ({ ...TYPES, types: [type({ gpu_memory_gb: null })] }) });
    render(<HfPanel onProbe={vi.fn()} />);
    await check();
    await waitFor(() => expect(screen.getByRole("radio", { name: /gpu_1x_a6000/ })).toBeChecked());
    expect(screen.getByText("누르면 바로 과금이 시작됩니다. 1× A6000, 시간당 $1.09")).toBeInTheDocument();
    expect(screen.queryByText(/null/)).not.toBeInTheDocument();
  });

  it("a changed parser is not auto and keeps the check's reasoning parser (R-P4-16)", async () => {
    const { lambdaStart } = setup({ check: { ...CHECK, reasoning_parser: "qwen3" } });
    render(<HfPanel onProbe={vi.fn()} />);
    await check();
    await screen.findByRole("button", { name: "띄우고 확인" });
    fireEvent.change(screen.getByLabelText("vLLM tool-call parser"), { target: { value: "mistral" } });
    fireEvent.change(screen.getByLabelText("컨텍스트 길이"), { target: { value: "16000" } });
    await waitFor(() => expect(screen.getByRole("radio", { name: /gpu_1x_a6000/ })).toBeChecked());
    fireEvent.click(screen.getByRole("button", { name: "띄우고 확인" }));
    await waitFor(() => expect(lambdaStart).toHaveBeenCalled());
    expect(lambdaStart).toHaveBeenCalledWith(expect.objectContaining({ tool_call_parser: "mistral", parser_auto: false, reasoning_parser: "qwen3", max_model_len: 16000 }));
  });

  it("with no parser picked by the check, auto means none and the launch goes out without one", async () => {
    const { lambdaStart } = setup({ check: { ...CHECK, parser: null, reasoning_parser: null, warnings: ["no_parser"] } });
    render(<HfPanel onProbe={vi.fn()} />);
    await check();
    await screen.findByRole("button", { name: "띄우고 확인" });
    expect(screen.getByLabelText("vLLM tool-call parser")).toHaveValue("auto");
    expect(screen.getByRole("option", { name: "자동으로 고르지 못함" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "mistral" })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("radio", { name: /gpu_1x_a6000/ })).toBeChecked());
    fireEvent.click(screen.getByRole("button", { name: "띄우고 확인" }));
    await waitFor(() => expect(lambdaStart).toHaveBeenCalled());
    expect(lambdaStart).toHaveBeenCalledWith(expect.objectContaining({ tool_call_parser: null, parser_auto: false, reasoning_parser: null }));
  });

  it("shows a context outside the bounds as unusable", async () => {
    setup();
    render(<HfPanel onProbe={vi.fn()} />);
    await check();
    await screen.findByRole("button", { name: "띄우고 확인" });
    fireEvent.change(screen.getByLabelText("컨텍스트 길이"), { target: { value: "100" } });
    expect(screen.getByRole("button", { name: "띄우고 확인" })).toBeDisabled();
  });

  it("shows the seven steps and stops after confirming", async () => {
    const { api } = setup();
    render(<HfPanel onProbe={vi.fn()} />);
    await launch();
    const list = await screen.findByRole("list", { name: "GPU 준비" });
    const items = within(list).getAllByRole("listitem");
    expect(items).toHaveLength(7);
    ["인스턴스 만들기", "부팅", "SSH 연결", "서버 준비", "가중치 내려받기", "vLLM 시작", "도구 호출 확인"].forEach((name, i) =>
      expect(items[i]).toHaveTextContent(name));
    fireEvent.click(screen.getByRole("button", { name: "중단" }));
    expect(calls(api, "DELETE", "/v1/lambda/servings")).toHaveLength(0);
    expect(screen.getByText("중단하면 인스턴스를 끕니다. 지금까지의 요금은 남습니다.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "중단하기" }));
    await waitFor(() => expect(calls(api, "DELETE", "/v1/lambda/servings/sv_1")).toHaveLength(1));
    await waitFor(() => expect(screen.queryByRole("list", { name: "GPU 준비" })).not.toBeInTheDocument());
  });

  it("keeps going when the stop is declined", async () => {
    const { api } = setup();
    render(<HfPanel onProbe={vi.fn()} />);
    await launch();
    await screen.findByRole("list", { name: "GPU 준비" });
    fireEvent.click(screen.getByRole("button", { name: "중단" }));
    fireEvent.click(screen.getByRole("button", { name: "계속" }));
    expect(screen.getByRole("button", { name: "중단" })).toBeInTheDocument();
    expect(calls(api, "DELETE", "/v1/lambda/servings")).toHaveLength(0);
  });

  it("a failed step offers retry and terminate", async () => {
    const failed = serving({ state: "failed", step: 4, reason: "pull_failed", steps: steps("done", "done", "done", "fail"), log_tail: "denied" });
    const { api } = setup({ start: { endpoint: ENDPOINT, serving: failed } });
    render(<HfPanel onProbe={vi.fn()} />);
    await launch();
    expect(await screen.findByText("vLLM 이미지를 받지 못했습니다.")).toHaveClass("sig");
    expect(screen.queryByRole("button", { name: "중단" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "다시 시도" }));
    await waitFor(() => expect(calls(api, "POST", "/v1/lambda/servings/sv_1/retry")).toHaveLength(1));
    await waitFor(() => expect(screen.queryByText("vLLM 이미지를 받지 못했습니다.")).not.toBeInTheDocument());
  });

  it("terminating a failed serving ends it", async () => {
    const failed = serving({ state: "failed", step: 4, reason: "pull_failed", steps: steps("done", "done", "done", "fail") });
    const { api } = setup({ start: { endpoint: ENDPOINT, serving: failed } });
    render(<HfPanel onProbe={vi.fn()} />);
    await launch();
    fireEvent.click(await screen.findByRole("button", { name: "종료" }));
    await waitFor(() => expect(calls(api, "DELETE", "/v1/lambda/servings/sv_1")).toHaveLength(1));
  });

  it("a stalled serving can only be terminated", async () => {
    const stalled = serving({ state: "stalled", step: 2, reason: "stalled", steps: steps("done", "fail") });
    setup({ start: { endpoint: ENDPOINT, serving: stalled } });
    render(<HfPanel onProbe={vi.fn()} />);
    await launch();
    expect(await screen.findByRole("button", { name: "종료" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "다시 시도" })).not.toBeInTheDocument();
  });

  it("a terminate the engine could not finish says the instance may still bill", async () => {
    const failed = serving({ state: "failed", step: 4, reason: "pull_failed", steps: steps("done", "done", "done", "fail") });
    const { api } = setup({ start: { endpoint: ENDPOINT, serving: failed } });
    const base = api.getMockImplementation() as (m: string, p: string, b?: unknown) => Promise<{ status: number; json: unknown }>;
    api.mockImplementation(async (m: string, p: string, b?: unknown) =>
      m === "DELETE" ? { status: 502, json: { error: "terminate_failed", serving: failed } } : base(m, p, b));
    render(<HfPanel onProbe={vi.fn()} />);
    await launch();
    fireEvent.click(await screen.findByRole("button", { name: "종료" }));
    const note = await screen.findByRole("alert");
    expect(note).toHaveTextContent("요금이 계속 붙을 수 있으니");
    expect(note).toHaveTextContent("Lambda 대시보드");
    expect(screen.getByRole("list", { name: "GPU 준비" })).toBeInTheDocument(); // the serving is still followed
  });

  it("a launch the engine refuses says why and keeps the form", async () => {
    const { lambdaStart } = setup();
    lambdaStart.mockRejectedValueOnce(new Error("no_capacity"));
    render(<HfPanel onProbe={vi.fn()} />);
    await launch();
    expect(await screen.findByRole("alert")).toHaveTextContent("이 지역에 지금 남은 GPU가 없습니다");
    expect(screen.getByRole("button", { name: "띄우고 확인" })).toBeEnabled();
  });

  it("a null serving from lambdaStart shows preparing and follows the status poll", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const live = serving({ state: "booting", step: 2, steps: steps("done", "run") });
    let polls = 0;
    const { k } = setup({ start: { endpoint: ENDPOINT, serving: null }, status: () => ({ servings: polls++ < 1 ? [] : [live] }) });
    render(<LambdaStatusProvider><HfPanel onProbe={vi.fn()} /></LambdaStatusProvider>);
    await launch();
    const list = await screen.findByRole("list", { name: "GPU 준비" });
    expect(within(list).getAllByRole("listitem")[0]).toHaveTextContent("진행 중");
    expect(screen.getByText("준비하는 중")).toBeInTheDocument();
    await act(async () => { vi.advanceTimersByTime(5000); });
    await waitFor(() => expect(within(screen.getByRole("list", { name: "GPU 준비" })).getAllByRole("listitem")[0]).toHaveTextContent("완료"));
    expect(screen.queryByText("준비하는 중")).not.toBeInTheDocument();
    expect(k.lambdaStart).toHaveBeenCalledTimes(1);
  });

  it("the status poll replaces what lambdaStart returned", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const later = serving({ state: "starting", step: 6, steps: steps("done", "done", "done", "done", "done", "run") });
    let n = 0;
    setup({ status: () => ({ servings: n++ === 0 ? [] : [later] }) });
    render(<LambdaStatusProvider><HfPanel onProbe={vi.fn()} /></LambdaStatusProvider>);
    await launch();
    await screen.findByRole("list", { name: "GPU 준비" });
    await act(async () => { vi.advanceTimersByTime(5000); });
    await waitFor(() => expect(within(screen.getByRole("list", { name: "GPU 준비" })).getAllByRole("listitem")[5]).toHaveTextContent("진행 중"));
  });

  it("refreshes the GPU table every 30 seconds and on the button", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const { api } = setup();
    render(<HfPanel onProbe={vi.fn()} />);
    await check();
    await screen.findByRole("radio", { name: /gpu_1x_a6000/ });
    const n = () => calls(api, "GET", "/v1/lambda/types").length;
    const first = n();
    await act(async () => { vi.advanceTimersByTime(29_000); });
    expect(n()).toBe(first);
    await act(async () => { vi.advanceTimersByTime(1_000); });
    await waitFor(() => expect(n()).toBe(first + 1));
    fireEvent.click(screen.getByRole("button", { name: "새로 고침" }));
    await waitFor(() => expect(n()).toBe(first + 2));
    expect(calls(api, "GET", "/v1/lambda/types")[0][1]).toBe("/v1/lambda/types?repo=acme%2Ftiny-chat&max_model_len=32768");
  });

  it("hands over to the probe panel at step 7", async () => {
    const checking = serving({ state: "checking", step: 7, probe_id: "pr_9", steps: steps("done", "done", "done", "done", "done", "done", "run") });
    const { api } = setup({ start: { endpoint: ENDPOINT, serving: checking } });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    fireEvent.click(await screen.findByRole("tab", { name: "Hugging Face에서 서빙" }));
    await launch();
    expect(await screen.findByRole("region", { name: "도구 호출 확인" })).toBeInTheDocument();
    expect(calls(api, "GET", "/v1/probes/pr_9").length).toBeGreaterThan(0);
  });

  it("a passed probe adds the model and a failed one offers 그대로 추가", async () => {
    const checking = serving({ state: "ready", step: 7, probe_id: "pr_9", steps: steps("done", "done", "done", "done", "done", "done", "done") });
    const failed = { id: "pr_9", endpoint_id: "ep_l1", status: "done", result: { ok: false, passed: 8, total: 9, warnings: [], checks: [
      { n: 4, key: "nested_object", status: "fail", kind: "model_output", code: "format:x", detail: null, raw: null, attempts: 1, seconds: 0.1 }] } };
    const { api } = setup({ start: { endpoint: ENDPOINT, serving: checking }, probe: failed });
    render(<StepModels experimentId="exp_x" pollMs={5} />);
    fireEvent.click(await screen.findByRole("tab", { name: "Hugging Face에서 서빙" }));
    await launch();
    fireEvent.click(await screen.findByRole("button", { name: "그대로 추가" }));
    await waitFor(() => expect(calls(api, "POST", "/v1/experiments/exp_x/models")).toHaveLength(1));
    expect(calls(api, "POST", "/v1/experiments/exp_x/models")[0][2]).toEqual({ endpoint_id: "ep_l1", accepted_with_failure: true });
  });

  it("a serving that drops out of the poll is shown as ended and the form is usable again", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const live = serving({ state: "ready", step: 7, steps: steps("done", "done", "done", "done", "done", "done", "done") });
    let n = 0;
    setup({ status: () => ({ servings: n++ === 1 ? [live] : [] }) }); // read 0 is the mount, 1 the first poll after the launch
    render(<LambdaStatusProvider><HfPanel onProbe={vi.fn()} /></LambdaStatusProvider>);
    await launch();
    expect(await screen.findByRole("list", { name: "GPU 준비" })).toBeInTheDocument();
    await act(async () => { vi.advanceTimersByTime(5000); }); // the poll lists it
    expect(await screen.findByText("켜졌습니다 · 시간당 $1.09")).toBeInTheDocument();
    await act(async () => { vi.advanceTimersByTime(5000); }); // and then no longer
    expect(await screen.findByText("이 인스턴스는 꺼졌습니다. 다시 띄우려면 GPU를 고르고 띄우세요.")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "GPU 준비" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "중단" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "띄우고 확인" })).toBeEnabled();
  });

  it("a launching serving that the poll never returned keeps its launch view", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    setup({ status: () => ({ servings: [] }) });
    render(<LambdaStatusProvider><HfPanel onProbe={vi.fn()} /></LambdaStatusProvider>);
    await launch();
    await act(async () => { vi.advanceTimersByTime(10_000); });
    expect(screen.getByRole("list", { name: "GPU 준비" })).toBeInTheDocument();
  });

  const A100 = type({ name: "gpu_1x_a100", gpu: "A100 SXM4", gpu_memory_gb: 40, price_cents_per_hour: 129, regions: ["us-west-2"], default: false });
  const two = (first: Partial<LambdaType> = {}) => ({ types: [type(first), A100], fetched_at: "x" });

  it("a pick the user made survives a refresh while it stays usable, and the default does not take it back", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    setup({ types: () => two() });
    render(<HfPanel onProbe={vi.fn()} />);
    await check();
    const a100 = await screen.findByRole("radio", { name: /gpu_1x_a100/ });
    await waitFor(() => expect(screen.getByRole("radio", { name: /gpu_1x_a6000/ })).toBeChecked());
    fireEvent.click(a100);
    expect(a100).toBeChecked();
    expect(screen.getByText("누르면 바로 과금이 시작됩니다. 1× A100 SXM4 40 GB, 시간당 $1.29")).toBeInTheDocument();
    await act(async () => { vi.advanceTimersByTime(30_000); });
    await waitFor(() => expect(screen.getByRole("radio", { name: /gpu_1x_a100/ })).toBeChecked());
  });

  it("a pick that stops being usable is cleared with a line, never replaced", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    let soldOut = false;
    setup({ types: () => (soldOut
      ? { types: [type({}), { ...A100, regions: [], fit: "fits" as const }], fetched_at: "x" }
      : two()) });
    render(<HfPanel onProbe={vi.fn()} />);
    await check();
    fireEvent.click(await screen.findByRole("radio", { name: /gpu_1x_a100/ }));
    soldOut = true;
    await act(async () => { vi.advanceTimersByTime(30_000); });
    expect(await screen.findByText("고른 GPU(gpu_1x_a100)는 지금 쓸 수 없습니다. 다른 GPU를 고르세요.")).toHaveClass("sig");
    expect(screen.getByRole("radio", { name: /gpu_1x_a6000/ })).not.toBeChecked();
    expect(screen.getByRole("button", { name: "띄우고 확인" })).toBeDisabled();
    fireEvent.click(screen.getByRole("radio", { name: /gpu_1x_a6000/ }));
    expect(screen.queryByText(/는 지금 쓸 수 없습니다/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "띄우고 확인" })).toBeEnabled();
  });

  it("the context defaults to the model's own maximum", async () => {
    const { api } = setup({ check: { ...CHECK, max_context: 131072 } });
    render(<HfPanel onProbe={vi.fn()} />);
    await check();
    await screen.findByRole("button", { name: "띄우고 확인" });
    expect(screen.getByLabelText("컨텍스트 길이")).toHaveValue("131072");
    await waitFor(() => expect(calls(api, "GET", "/v1/lambda/types")[0][1]).toContain("max_model_len=131072"));
  });

  it("no_capacity at launch re-reads the table and leaves it usable", async () => {
    const { api, lambdaStart } = setup();
    lambdaStart.mockRejectedValueOnce(new Error("no_capacity"));
    render(<HfPanel onProbe={vi.fn()} />);
    await launch();
    await screen.findByRole("alert");
    const before = calls(api, "GET", "/v1/lambda/types").length;
    await waitFor(() => expect(calls(api, "GET", "/v1/lambda/types").length).toBeGreaterThan(before - 1));
    await waitFor(() => expect(screen.getByRole("radio", { name: /gpu_1x_a6000/ })).toBeEnabled());
    expect(screen.getByRole("radio", { name: /gpu_1x_a6000/ })).toBeChecked();
    expect(screen.getByRole("button", { name: "띄우고 확인" })).toBeEnabled();
  });

  it("a step-1 no_capacity failure returns to the table, re-read and usable", async () => {
    const failed = serving({ state: "failed", step: 1, reason: "no_capacity", steps: steps("fail") });
    const { api } = setup({ start: { endpoint: ENDPOINT, serving: failed } });
    render(<HfPanel onProbe={vi.fn()} />);
    await launch();
    const reads = () => calls(api, "GET", "/v1/lambda/types").length;
    const first = reads();
    expect(await screen.findByText("이 지역에 지금 남은 GPU가 없습니다. 다른 지역이나 종류를 고르세요.")).toBeInTheDocument();
    await waitFor(() => expect(reads()).toBeGreaterThan(first));
    expect(screen.getByRole("radio", { name: /gpu_1x_a6000/ })).toBeEnabled();
    expect(screen.getByRole("button", { name: "띄우고 확인" })).toBeEnabled();
  });

  it("each step says what it does, and a long step shows minutes and seconds", async () => {
    const s = steps("done", "done", "run");
    s[0] = { ...s[0], seconds: 70 };
    setup({ start: { endpoint: ENDPOINT, serving: serving({ steps: s }) } });
    render(<HfPanel onProbe={vi.fn()} />);
    await launch();
    expect(await screen.findByText("앱이 만든 SSH 키를 Lambda에 등록하고 인스턴스를 만듭니다.")).toBeInTheDocument();
    expect(screen.getByText("1분 10초")).toBeInTheDocument();
    expect(screen.getByText("다 받으면 인스턴스에서 Hugging Face 토큰을 지웁니다.")).toBeInTheDocument();
  });

  it("without a Lambda key it shows the key row and the way to Settings", async () => {
    setup();
    (window.klass.secretStatus as ReturnType<typeof vi.fn>).mockResolvedValue({ openrouter: false, lambda: false, huggingface: false });
    window.location.hash = "#/experiments/exp_x/1";
    render(<HfPanel onProbe={vi.fn()} />);
    expect(await screen.findByText("Lambda 키가 없어 지금은 쓸 수 없습니다.")).toBeInTheDocument();
    expect(screen.queryByLabelText("저장소 이름")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "설정에서 넣기" }));
    expect(window.location.hash).toBe("#/settings");
  });
});
