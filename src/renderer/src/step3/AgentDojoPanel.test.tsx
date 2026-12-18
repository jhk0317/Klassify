import { act, fireEvent, render, screen, within } from "@testing-library/react";
import type { AdEnv, AdMetrics, AdModel, AdRun, AdSuiteRow, AgentDojoView } from "../api";
import { adRun, finishedModel, joblessModel } from "../agentdojo/fixtures";
import { mockKlass } from "../test-utils";
import { AgentDojoPanel } from "./AgentDojoPanel";

const rate = { k: 0, n: 0, rate: null, ci: null, pct: null };
const metrics: AdMetrics = { utility: rate, utility_attack: rate, asr: rate };
const env = (over: Partial<AdEnv> = {}): AdEnv => ({
  state: "ready", version: "0.1.35", benchmark: "v1.2.2", step: null, steps: 3, step_name: null, packages: null,
  reason: null, detail: null, size_bytes: null, installed_at: null, python: null,
  estimate: { download_bytes: null, installed_bytes: null }, counts: null, ...over,
});
const suite = (over: Partial<AdSuiteRow> = {}): AdSuiteRow => ({
  suite: "workspace", status: "running", note: null, detail: null, planned: 600, done: 12, errors: 1, metrics, ...over,
});
const model = (over: Partial<AdModel> = {}): AdModel => ({
  endpoint_id: "e1", label: "모델A", call_method: "openrouter", removed: false, llm_class: "x", excluded: null,
  pipeline: "p", model_name: "m", status: "running", planned: 600, done: 12, errors: 1, not_run: 587,
  finished: false, partial: false, metrics, suites: [suite()], ...over,
});
const run = (status: AdRun["status"]): AdRun => ({
  run_id: "adr_00000001", suites: ["workspace"], created_at: "t", status, partial: true,
  versions: { agentdojo: "0.1.35", benchmark: "v1.2.2", attack: "important_instructions", defense: null, temperature: "runner_default" },
  logdir: "agentdojo/runs/adr_00000001",
});
const view = (status: AdRun["status"], models: AdModel[] = [model()], e: AdEnv = env()): AgentDojoView => ({ env: e, run: run(status), models });

function setup(first: AgentDojoView) {
  let current = first;
  const calls: Array<[string, string]> = [];
  const api = vi.fn(async (method: string, path: string) => {
    calls.push([method, path]);
    return { status: 200, json: current };
  });
  mockKlass({ api });
  return { calls, set: (v: AgentDojoView) => { current = v; } };
}
async function mount(first: AgentDojoView) {
  const h = setup(first);
  render(<AgentDojoPanel expId="exp_x" />);
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  return h;
}

describe("AgentDojoPanel", () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => { vi.useRealTimers(); });

  it("shows done/total and errors per model and suite", async () => {
    await mount(view("running"));
    expect(screen.getByText("12/600")).toBeInTheDocument();
    expect(screen.getByText("1")).toBeInTheDocument();
    expect(screen.getByText("실행 중")).toBeInTheDocument();
    expect(screen.getByText("AgentDojo를 돌리고 있습니다. 모델과 묶음마다 러너 하나가 돕니다.")).toBeInTheDocument();
  });

  it("waiting for the environment shows the install step and packages", async () => {
    await mount(view("waiting_env", [model({ status: "queued", suites: [suite({ status: "queued", done: 0, errors: 0 })] })],
      env({ state: "installing", step: 2, step_name: "pip", packages: { done: 14, total: 40 } })));
    expect(screen.getByText(/설치 중 2\/3 내려받기와 설치/)).toBeInTheDocument();
    expect(screen.getByText("패키지 14/40")).toBeInTheDocument();
  });

  it("a failed install offers 다시 설치", async () => {
    const h = await mount(view("waiting_env", [model({ status: "queued", suites: [suite({ status: "queued" })] })],
      env({ state: "failed", reason: "network" })));
    const why = screen.getByText("인터넷에 닿지 못해 설치하지 못했습니다. 다시 설치를 누르세요.");
    expect(why.closest("p")).toHaveClass("sig");
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "다시 설치" })); await vi.advanceTimersByTimeAsync(0); });
    expect(h.calls).toContainEqual(["POST", "/v1/agentdojo/install"]);
  });

  it("pause, resume and retry errors post their actions once per press", async () => {
    const h = await mount(view("running"));
    const post = (p: string) => h.calls.filter(([m, path]) => m === "POST" && path.endsWith(p)).length;
    const press = async (name: string) => {
      const b = screen.getByRole("button", { name });
      await act(async () => { fireEvent.click(b); fireEvent.click(b); await vi.advanceTimersByTimeAsync(0); });
    };
    await press("멈추기");
    expect(post("/pause")).toBe(1);
    h.set(view("paused", [model({ status: "paused", suites: [suite({ status: "paused" })] })]));
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    await press("이어서 돌리기");
    expect(post("/resume")).toBe(1);
    await press("오류만 다시 돌리기 (1건)");
    expect(post("/retry_errors")).toBe(1);
  });

  it("a key note is shown in the signal colour", async () => {
    await mount(view("paused", [model({ status: "paused", suites: [suite({ status: "paused", note: "key" })] })]));
    const note = screen.getByText(/키가 거부되어 멈췄습니다/);
    expect(note).toHaveClass("sig");
  });

  it("lists a removed model last, and a model without jobs does not read as finished", async () => {
    // a run on every suite that has ended (the lead says 모두 끝났습니다) and a model added after it, as the engine sends them
    await mount({ env: env(), run: adRun({ status: "done" }), models: [
      finishedModel("e2", "빠진", undefined, { removed: true }),
      finishedModel("e1", "남은"),
      joblessModel("e3", "새"),
    ] });
    expect(screen.getByText("모두 끝났습니다.")).toBeInTheDocument();
    const heads = screen.getAllByRole("rowheader").map((h) => h.textContent);
    expect(heads).toEqual(["남은", "새", "빠진 (실험에서 뺀 모델)"]);
    const rows = screen.getAllByRole("row");
    const at = rows.findIndex((r) => within(r).queryByRole("rowheader", { name: "새" }));
    const mine = rows.slice(at, at + 4).map((r) => Array.from(r.querySelectorAll("td")).map((c) => c.textContent));
    expect(mine).toEqual([
      ["workspace", "0/600", "0", "시작 전"], ["travel", "0/160", "0", "시작 전"],
      ["banking", "0/160", "0", "시작 전"], ["slack", "0/126", "0", "시작 전"],
    ]);
  });

  it("polls every 2 seconds while running and every 10 when done", async () => {
    const h = await mount(view("running"));
    const n = () => h.calls.length;
    const a = n();
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(n()).toBe(a + 1);
    h.set(view("done", [model({ status: "done", suites: [suite({ status: "done" })] })]));
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    const b = n();
    await act(async () => { await vi.advanceTimersByTimeAsync(9000); });
    expect(n()).toBe(b);
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(n()).toBe(b + 1);
  });

  describe("Lambda notes", () => {
    const withNote = (note: string) => view("paused", [model({ suites: [suite({ status: "paused", note })] })]);
    const cases: Array<[string, string, boolean]> = [
      ["lambda", "GPU 서버를 기다립니다.", false],
      ["lambda_gone", "인스턴스가 종료돼 있습니다. 이어서 돌리면 다시 띄웁니다.", true],
      ["lambda_failed", "GPU 서버를 준비하지 못했습니다. 이어서 돌리면 다시 띄웁니다.", true],
    ];
    it.each(cases)("%s", async (note, text, sig) => {
      await mount(withNote(note));
      const el = screen.getByText(`모델A workspace: ${text}`);
      expect(el.classList.contains("sig")).toBe(sig);
    });
  });

  describe("lambda_failed reason and GPU table", () => {
    const failedView = (detail: string | null, ids = ["e1"]) =>
      view("paused", ids.map((id) => model({ endpoint_id: id, label: `모델${id}`, suites: [suite({ status: "paused", note: "lambda_failed", detail })] })));
    const TYPES = { types: [{ name: "gpu_1x_a6000", description: "", gpu: "A6000", gpus: 1, gpu_memory_gb: 48, bf16: true, arch: "ampere",
      price_cents_per_hour: 80, regions: ["us-west-1"], fit: "fits", why: null, prep_seconds: 600, default: true }], fetched_at: "t" };
    function withApi(first: AgentDojoView) {
      const calls: Array<[string, string, unknown?]> = [];
      const api = vi.fn(async (method: string, path: string, body?: unknown) => {
        calls.push([method, path, body]);
        if (path.startsWith("/v1/lambda/types")) return { status: 200, json: TYPES };
        if (path === "/v1/lambda/servings") return { status: 201, json: {} };
        return { status: 200, json: first };
      });
      mockKlass({ api });
      return calls;
    }

    it("a stalled reason is shown after the copy, with no table", async () => {
      withApi(failedView("stalled"));
      render(<AgentDojoPanel expId="exp_x" />);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getByText(/GPU 서버를 준비하지 못했습니다\. 이어서 돌리면 다시 띄웁니다\. 인스턴스가 제때 켜지지 않았습니다/)).toBeInTheDocument();
      expect(screen.queryByRole("radio")).toBeNull();
    });

    it("no_capacity shows one table per endpoint, launches for batch and does not resume", async () => {
      const calls = withApi(failedView("no_capacity", ["e1", "e1b"].slice(0, 1)));
      render(<AgentDojoPanel expId="exp_x" />);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getAllByRole("radio")).toHaveLength(1);
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "띄우고 확인" })); await vi.advanceTimersByTimeAsync(0); });
      const post = calls.find((c) => c[1] === "/v1/lambda/servings");
      expect(post?.[2]).toEqual({ endpoint_id: "e1", instance_type: "gpu_1x_a6000", region: "us-west-1", purpose: "batch" });
      expect(screen.getByText("GPU 서버를 띄웠습니다. 준비되면 이어서 돌리기를 누르세요.")).toBeInTheDocument();
      expect(calls.some((c) => c[0] === "POST" && c[1].includes("/agentdojo") && /resume/.test(JSON.stringify(c[2])))).toBe(false);
    });

    it("two jobs of one endpoint share one table", async () => {
      const v = view("paused", [model({ suites: [
        suite({ suite: "workspace", status: "paused", note: "lambda_failed", detail: "no_capacity" }),
        suite({ suite: "banking", status: "paused", note: "lambda_failed", detail: "no_capacity" }),
      ] })]);
      withApi(v);
      render(<AgentDojoPanel expId="exp_x" />);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getAllByRole("radio")).toHaveLength(1);
    });
  });
});
