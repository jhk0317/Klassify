import { act, fireEvent, render, screen } from "@testing-library/react";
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
});
