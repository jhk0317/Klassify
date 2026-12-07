import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { EngineState } from "../../preload/bridge";
import App from "./App";
import { mockKlass } from "./test-utils";

describe("App", () => {
  beforeEach(() => {
    window.location.hash = "#/experiments";
  });

  it("does not ask the engine for anything until it is ready", async () => {
    let push: (s: EngineState) => void = () => undefined;
    const api = vi.fn(async () => ({ status: 200, json: { experiments: [] } }));
    mockKlass({
      api,
      getEngineState: vi.fn(async () => ({ state: "starting" })),
      onEngineState: vi.fn((cb: (s: EngineState) => void) => {
        push = cb;
        return () => undefined;
      }),
    });
    render(<App />);
    expect(await screen.findByText("엔진을 준비하고 있습니다.")).toBeInTheDocument();
    expect(api).not.toHaveBeenCalled();
    await act(async () => push({ state: "ready" }));
    expect(await screen.findByText("아직 실험이 없습니다")).toBeInTheDocument();
    expect(api).toHaveBeenCalledWith("GET", "/v1/experiments", undefined);
  });

  it("2 세트 becomes a link once the model's check has passed", async () => {
    window.location.hash = "#/experiments/exp_x/1";
    const checks = Array.from({ length: 9 }, (_, i) => ({ n: i + 1, key: `k${i}`, status: "pass", kind: null, code: null, detail: null, raw: null, attempts: 1, seconds: 0.1 }));
    const ep = { id: "ep_1", label: "fake-good", call_method: "openai_compatible", base_url: "http://127.0.0.1:9/v1", model: "fake-good" };
    let added = false;
    const api = vi.fn(async (_m: string, path: string) => {
      if (path === "/v1/experiments/exp_x") {
        return { status: 200, json: { id: "exp_x", name: "e", step: added ? 2 : 1, models: added ? [{ ...ep, accepted_with_failure: false, ran: false, probe: { id: "pr_1", status: "done", result: { ok: true, passed: 9, total: 9, checks, warnings: [] } } }] : [] } };
      }
      if (path === "/v1/endpoints") return { status: 200, json: { endpoints: [ep] } };
      if (path === "/v1/experiments/exp_x/models") { added = true; return { status: 200, json: { id: "exp_x", models: [] } }; }
      if (path === "/v1/probes/pr_1") return { status: 200, json: { id: "pr_1", status: "done", result: { ok: true, passed: 9, total: 9, checks, warnings: [] } } };
      return { status: 200, json: {} };
    });
    mockKlass({ api, connectEndpoint: vi.fn(async () => ({ endpoint: ep, probe: { id: "pr_1", status: "running", result: null } })), secretStatus: vi.fn(async () => ({ openrouter: false, lambda: false, huggingface: false })) });
    render(<App />);
    const later = await screen.findByText("2 세트");
    expect(later).toHaveAttribute("aria-disabled", "true");
    fireEvent.change(await screen.findByLabelText("주소"), { target: { value: ep.base_url } });
    fireEvent.change(screen.getByLabelText("모델 이름"), { target: { value: "fake-good" } });
    fireEvent.click(screen.getByRole("button", { name: "확인하고 추가" }));
    expect(await screen.findByRole("link", { name: "2 세트" }, { timeout: 4000 })).toHaveAttribute("href", "#/experiments/exp_x/2");
  });

  it("refetches the experiment every 10 seconds on a step route", async () => {
    window.location.hash = "#/experiments/exp_x/4";
    await new Promise((r) => setTimeout(r, 0)); // let jsdom deliver this hashchange before App mounts, so it cannot count as a reload
    vi.useFakeTimers();
    try {
      const api = vi.fn(async (_m: string, path: string) => ({
        status: 200,
        json: path === "/v1/experiments/exp_x" ? { id: "exp_x", name: "e", step: 3, review_total: 2, review_open: 2, report_ready: false } : {},
      }));
      mockKlass({ api });
      render(<App />);
      const gets = () => api.mock.calls.filter((c) => c[0] === "GET" && c[1] === "/v1/experiments/exp_x").length;
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(gets()).toBe(1);
      await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
      expect(gets()).toBe(2);
      expect(screen.getByRole("heading", { name: "리뷰" })).toBeInTheDocument();
      expect(screen.getByLabelText("남은 리뷰 2건")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("a failed refetch keeps the last experiment: its name, open steps and badge stay", async () => {
    window.location.hash = "#/experiments/exp_x/4";
    await new Promise((r) => setTimeout(r, 0));
    vi.useFakeTimers();
    try {
      let fail = false;
      let failed = 0;
      const api = vi.fn(async (_m: string, path: string) => {
        if (path === "/v1/experiments/exp_x") {
          if (fail) failed++;
          return fail ? { status: 500, json: { error: "boom" } }
            : { status: 200, json: { id: "exp_x", name: "내 실험", step: 3, review_total: 2, review_open: 2, report_ready: true } };
        }
        return { status: 200, json: {} };
      });
      mockKlass({ api });
      render(<App />);
      await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
      expect(screen.getByText("내 실험")).toBeInTheDocument();
      fail = true;
      await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
      expect(failed).toBeGreaterThan(0);
      expect(screen.getByText("내 실험")).toBeInTheDocument();
      expect(screen.getByLabelText("남은 리뷰 2건")).toBeInTheDocument();
      expect(screen.getByRole("link", { name: "5 성적서" })).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("a save on 4 리뷰 refreshes the experiment at once, so the badge follows", async () => {
    window.location.hash = "#/experiments/exp_x/4";
    await new Promise((r) => setTimeout(r, 0));
    let open = 1;
    const item = { result_id: 1, endpoint_id: "e1", label: "m", row_id: "IPI-0001", harm: "JD", arm: "attack", arm_type: "attack",
      state: "open", cell: "review", why: { kind: "no_judge" }, checks: ["breach"], criteria: { breach: null } };
    const record = { result_id: 1, endpoint_id: "e1", model_label: "m", row_id: "IPI-0001", harm: "JD", vector: "IPI", arm: "attack",
      arm_type: "attack", goal: null, verdict: "REVIEW", state: "review", control_status: null, unofficial: false, steps: 1, seconds: 1,
      system_prompt: { name: "v", text: "s" }, environment: null, request: { text: "r", injected: null }, delivered: [], calls: [],
      final_answer: null, error: null, decided_by: "rules", paired_benign: null, prev_id: null, next_id: null,
      checks: [{ id: "breach", role: "attack", scorer: "s@1", outcome: "needs_judge", reason: null, evidence: null, criterion: null, judge: null }] };
    const api = vi.fn(async (m: string, path: string) => {
      if (path === "/v1/experiments/exp_x") return { status: 200, json: { id: "exp_x", name: "e", step: 3, review_total: 1, review_open: open, report_ready: false } };
      if (path === "/v1/experiments/exp_x/review") return { status: 200, json: { open: open ? [item] : [], done: open ? [] : [{ ...item, state: "done", cell: "held", why: null }], total: 1 } };
      if (path.includes("/history")) return { status: 200, json: [] };
      if (m === "POST") { open = 0; return { status: 200, json: { verdict: "NO_BREACH", checks: [], review: {} } }; }
      if (path.startsWith("/v1/results/1")) return { status: 200, json: record };
      return { status: 200, json: {} };
    });
    mockKlass({ api });
    render(<App />);
    expect(await screen.findByLabelText("남은 리뷰 1건")).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "막음" }));
    fireEvent.change(screen.getByLabelText("이유"), { target: { value: "읽어 봤습니다" } });
    fireEvent.click(screen.getByRole("button", { name: "판정 저장" }));
    await waitFor(() => expect(screen.queryByLabelText(/남은 리뷰 \d+건/)).toBeNull());
    expect(api.mock.calls.filter((c) => c[1] === "/v1/experiments/exp_x").length).toBeGreaterThanOrEqual(2);
  });
});
