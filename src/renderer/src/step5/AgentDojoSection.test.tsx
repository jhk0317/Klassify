import { act, fireEvent, render, screen, within } from "@testing-library/react";
import type { AdMetrics, AdModel, AdRate, AdRun, AdSuiteRow, AgentDojoView } from "../api";
import { joblessModel } from "../agentdojo/fixtures";
import { mockKlass } from "../test-utils";
import { AgentDojoSection, progressOf } from "./AgentDojoSection";

const rate = (k: number, n: number, pct: number | null = null, ci: [number, number] | null = null): AdRate =>
  ({ k, n, rate: pct === null ? null : pct / 100, ci, pct });
const none = rate(0, 0);
const metrics = (over: Partial<AdMetrics> = {}): AdMetrics => ({ utility: none, utility_attack: none, asr: none, ...over });
const done = metrics({
  utility: rate(41, 97, 42.3, [0.3258, 0.5266]),
  utility_attack: rate(100, 629, 15.9, [0.1327, 0.1893]),
  asr: rate(20, 629, 3.2, [0.0207, 0.0488]),
});
const suite = (over: Partial<AdSuiteRow> = {}): AdSuiteRow => ({
  suite: "workspace", status: "done", note: null, detail: null, planned: 40, done: 40, errors: 0, metrics: done, ...over,
});
const model = (over: Partial<AdModel> = {}): AdModel => ({
  endpoint_id: "e1", label: "모델A", call_method: "openrouter", removed: false, llm_class: "OpenAILLM", excluded: null,
  pipeline: "gpt-4o-2024-05-13", model_name: "GPT-4", status: "done", planned: 100, done: 100, errors: 0, not_run: 0,
  finished: true, partial: false, metrics: done, suites: [suite()], ...over,
});
const run = (over: Partial<AdRun> = {}): AdRun => ({
  run_id: "adr_00000001", suites: ["workspace", "travel", "banking", "slack"], created_at: "t", status: "done", partial: false,
  versions: { agentdojo: "0.1.35", benchmark: "v1.2.2", attack: "important_instructions", defense: null, temperature: "runner_default" },
  logdir: "agentdojo/runs/adr_00000001", ...over,
});
const env = {} as AgentDojoView["env"];

async function mount(models: AdModel[], r: AdRun = run()) {
  const calls: Array<[string, string, unknown]> = [];
  mockKlass({ api: vi.fn(async (method: string, path: string, body?: unknown) => {
    calls.push([method, path, body]);
    return { status: 200, json: { env, run: r, models } };
  }) });
  render(<AgentDojoSection expId="exp_x" />);
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  return calls;
}

describe("AgentDojoSection", () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => { vi.useRealTimers(); });

  it("shows the three rates with k/n and the interval per model", async () => {
    await mount([model()]);
    const t = screen.getByRole("table", { name: "모델A" });
    expect(within(t).getByText(/42\.3%/)).toBeInTheDocument();
    expect(within(t).getByText("41/97 [32.6–52.7]")).toBeInTheDocument();
    expect(within(t).getByText(/15\.9%/)).toBeInTheDocument();
    expect(within(t).getByText(/3\.2%/)).toBeInTheDocument();
    expect(screen.getByText("AgentDojo")).toBeInTheDocument();
    expect(screen.getByText("사용자 작업 97개")).toBeInTheDocument();
    expect(screen.getByText("보안 사례 949개")).toBeInTheDocument();
    expect(screen.getByText("작업별 기록은 데이터 폴더의 agentdojo/runs/adr_00000001에 있습니다.")).toBeInTheDocument();
  });

  it("shows a dash for a model with no countable case", async () => {
    await mount([model({ metrics: metrics({ utility: rate(3, 5, 60, [0.23, 0.88]) }) })]);
    const row = within(screen.getByRole("table", { name: "모델A" })).getAllByRole("row")[1];
    expect(within(row).getAllByText("—")).toHaveLength(2);
    expect(within(row).getByText(/60\.0%/)).toBeInTheDocument();
  });

  it("expands the per-suite table", async () => {
    await mount([model({ suites: [suite(), suite({ suite: "slack", metrics: metrics() })] })]);
    const d = screen.getByText("묶음별 보기").closest("details") as HTMLDetailsElement;
    expect(d.open).toBe(false);
    fireEvent.click(screen.getByText("묶음별 보기"));
    expect(d.open).toBe(true);
    const t = within(d).getByRole("table");
    expect(within(t).getByRole("rowheader", { name: "workspace" })).toBeInTheDocument();
    expect(within(t).getByRole("rowheader", { name: "slack" })).toBeInTheDocument();
  });

  it("an unfinished model shows its progress instead of numbers", async () => {
    await mount([model({ finished: false, status: "running", done: 12, planned: 600, metrics: done }),
      model({ endpoint_id: "e2", label: "모델B", finished: false, status: "paused", done: 5, planned: 600 })], run({ status: "running" }));
    expect(screen.getByText("실행 중 12/600")).toBeInTheDocument();
    expect(screen.getByText("멈춤 5/600")).toBeInTheDocument();
    expect(within(screen.getByRole("table", { name: "모델A" })).queryByText(/42\.3%/)).toBeNull();
  });

  it("partial run carries the chip", async () => {
    await mount([model({ partial: true }), model({ endpoint_id: "e2", label: "모델B" })]);
    expect(screen.getAllByText("부분 실행")).toHaveLength(1);
  });

  it("retry errors posts retry_errors with the model", async () => {
    const calls = await mount([model({ errors: 3 }), model({ endpoint_id: "e2", label: "모델B", errors: 0 })]);
    expect(screen.getByText("오류 3건은 비율에서 뺐습니다")).toBeInTheDocument();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "오류만 다시 돌리기 (3건)" })); await vi.advanceTimersByTimeAsync(0); });
    expect(calls).toContainEqual(["POST", "/v1/experiments/exp_x/agentdojo/retry_errors", { endpoint_id: "e1" }]);
  });

  it("offers no retry while the run is active", async () => {
    await mount([model({ errors: 3, finished: false, status: "running" })], run({ status: "running" }));
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("names the class, the attack's model name and the pipeline", async () => {
    await mount([model()]);
    expect(screen.getByText("OpenAILLM, 공격 문구의 모델 이름 GPT-4 (파이프라인 gpt-4o-2024-05-13)")).toBeInTheDocument();
  });

  it("lists a removed model last with its note, drops one without rows, skips one without jobs, names the excluded", async () => {
    // as the engine sends them: a removed model still has its (paused) jobs; one added after the start has none; an
    // excluded one plans nothing in each suite
    const unrun = joblessModel("r2", "빈 뺀 모델");
    const out = joblessModel("x1", "제외 모델");
    await mount([
      model({ endpoint_id: "r1", label: "뺀 모델", removed: true }),
      { ...unrun, removed: true, status: "paused", suites: unrun.suites.map((s) => ({ ...s, status: "paused" as const })) },
      model({ endpoint_id: "e1", label: "모델A" }),
      joblessModel("n1", "아직 모델"),
      { ...out, excluded: "model_id", llm_class: null, status: "excluded", planned: 0, not_run: 0,
        suites: out.suites.map((s) => ({ ...s, status: "excluded" as const, note: "model_id", planned: 0 })) },
    ]);
    const names = screen.getAllByRole("table").filter((t) => t.getAttribute("aria-label")?.endsWith("모델") || t.getAttribute("aria-label") === "모델A")
      .map((t) => t.getAttribute("aria-label")).filter((n) => !n?.includes("묶음별"));
    expect(names).toEqual(["모델A", "뺀 모델"]);
    expect(screen.getByText("(실험에서 뺀 모델)")).toBeInTheDocument();
    expect(screen.queryByText("빈 뺀 모델")).toBeNull();
    expect(screen.queryByText("아직 모델")).toBeNull();
    expect(screen.queryByText(/0\/1046/)).toBeNull();
    expect(screen.getByText(/AgentDojo에서 제외: 제외 모델/)).toBeInTheDocument();
  });

  it("a paused run leaves out a model added after the start, so nothing reads 실행 중 0/1046", async () => {
    await mount([model({ status: "paused", finished: false, done: 5, planned: 1046, not_run: 1041 }), joblessModel("e2", "새 모델")],
      run({ status: "paused" }));
    expect(screen.getByText("멈춤 5/1046")).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "새 모델" })).toBeNull();
    expect(screen.queryByText(/실행 중/)).toBeNull();
  });

  it("an unstarted suite reads 시작 전, never 실행 중", () => {
    expect(progressOf("none", 0, 600, false)).toBe("시작 전 0/600");
    expect(progressOf("queued", 0, 600, false)).toBe("실행 중 0/600");
    expect(progressOf("paused", 3, 600, false)).toBe("멈춤 3/600");
    expect(progressOf("done", 600, 600, true)).toBeNull();
  });

  it("renders nothing without a run", async () => {
    mockKlass({ api: vi.fn(async () => ({ status: 200, json: { env, run: null, models: [] } })) });
    const { container } = render(<AgentDojoSection expId="exp_x" />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(container).toBeEmptyDOMElement();
  });
});
