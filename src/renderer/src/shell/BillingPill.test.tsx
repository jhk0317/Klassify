import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { LambdaStatusProvider } from "../lambda/LambdaStatus";
import type { LambdaStatus, ServingView } from "../lambda/types";
import { mockKlass } from "../test-utils";
import { StepHeader } from "./StepHeader";
import { TopHeader } from "./TopHeader";

const NOW = Date.parse("2026-12-18T10:00:00Z");
const serving = (over: Partial<ServingView> = {}): ServingView => ({
  id: "sv_1", endpoint_id: "ep_l1", repo: "acme/tiny-chat", instance_type: "gpu_1x_a6000", gpu: "A6000", gpus: 1, region: "us-west-1",
  price_cents_per_hour: 109, state: "ready", step: 7, steps: [], reason: null, billable: true, spent_cents: 240,
  first_healthy: "2026-12-18T09:00:00Z", idle_ends_at: null, kept_for_paused: false, in_use: false, probe_id: null, download: null, log_tail: null, ...over,
});
const status = (over: Partial<LambdaStatus> = {}): LambdaStatus => ({
  key: true, hf_token: true, lambda: "ok", api: "ok", ssh: "ok", ssh_fingerprint: null,
  settings: { idle_minutes: 20, quit_with_runs: "keep", watchdog: true, watchdog_hours: 12 },
  servings: [serving()],
  billing: { count: 1, cents_per_hour: 109, spent_cents: 240, gpu: "A6000", idle_ends_at: null, kept_for_paused: false, unknown: false },
  notices: [], ...over,
});

function setup(s: LambdaStatus) {
  const api = vi.fn(async (_m: string, path: string) => ({ status: 200, json: path === "/v1/lambda" ? s : {} }));
  mockKlass({ api });
  return api;
}
const top = () => (
  <LambdaStatusProvider><TopHeader route={{ name: "experiments" }} /></LambdaStatusProvider>
);

describe("BillingPill", () => {
  beforeEach(() => { vi.useFakeTimers({ toFake: ["Date"], now: NOW }); });
  afterEach(() => { vi.useRealTimers(); });

  it("shows the pill only while billing, in the signal colour", async () => {
    setup(status({ billing: null, servings: [] }));
    const { unmount } = render(top());
    await act(async () => { await Promise.resolve(); });
    expect(screen.queryByText(/시간당/)).toBeNull();
    unmount();
    setup(status());
    render(top());
    const pill = await screen.findByText(/시간당/);
    expect(pill.closest(".hd-bill")).toHaveClass("sig");
    expect(pill).toHaveAttribute("title", "세금 별도");
    expect(pill).toHaveAttribute("href", "#/settings/lambda");
  });

  it("pill text for one A6000", async () => {
    setup(status());
    render(top());
    expect(await screen.findByText("GPU A6000 시간당 $1.09 지금까지 약 $2.40")).toBeInTheDocument();
  });

  it("pill text for several GPUs, in both headers", async () => {
    setup(status({ billing: { count: 2, cents_per_hour: 218, spent_cents: 500, gpu: "A6000", idle_ends_at: null, kept_for_paused: false, unknown: false } }));
    render(<LambdaStatusProvider><StepHeader experimentId="e1" step={1} reachable={1} /></LambdaStatusProvider>);
    expect(await screen.findByText("GPU 2대 시간당 $2.18 지금까지 약 $5.00")).toBeInTheDocument();
  });

  it("pill says booting while the only serving has not been healthy", async () => {
    setup(status({ servings: [serving({ state: "booting", first_healthy: null })] }));
    render(top());
    expect(await screen.findByText("GPU A6000 부팅 중 시간당 $1.09")).toBeInTheDocument();
  });

  it("pill shows idle minutes and keeps it on", async () => {
    const api = setup(status({
      servings: [serving({ idle_ends_at: new Date(NOW + 4.2 * 60000).toISOString() }), serving({ id: "sv_2", idle_ends_at: new Date(NOW + 60000).toISOString() }), serving({ id: "sv_3", billable: false, idle_ends_at: new Date(NOW + 60000).toISOString() })],
      billing: { count: 2, cents_per_hour: 218, spent_cents: 500, gpu: "A6000", idle_ends_at: new Date(NOW + 4.2 * 60000).toISOString(), kept_for_paused: false, unknown: false },
    }));
    render(top());
    expect(await screen.findByText("5분 뒤 종료")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "더 켜 두기" }));
    await waitFor(() => expect(api).toHaveBeenCalledWith("POST", "/v1/lambda/servings/sv_1/keep", undefined));
    expect(api).toHaveBeenCalledWith("POST", "/v1/lambda/servings/sv_2/keep", undefined);
    expect(api).not.toHaveBeenCalledWith("POST", "/v1/lambda/servings/sv_3/keep", undefined);
  });

  it("pill floors the idle minutes at one", async () => {
    setup(status({ billing: { count: 1, cents_per_hour: 109, spent_cents: 1, gpu: "A6000", idle_ends_at: new Date(NOW - 5000).toISOString(), kept_for_paused: false, unknown: false } }));
    render(top());
    expect(await screen.findByText("1분 뒤 종료")).toBeInTheDocument();
  });

  it("pill says why it stays on for a paused run, and when the state is unknown", async () => {
    setup(status({ billing: { count: 1, cents_per_hour: 109, spent_cents: 1, gpu: "A6000", idle_ends_at: null, kept_for_paused: true, unknown: true } }));
    render(top());
    expect(await screen.findByText("일시정지한 실행이 있어 켜 둡니다")).toBeInTheDocument();
    expect(screen.getByText("상태 모름")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "더 켜 두기" })).toBeNull();
  });

  it("a failed keep shows the failure in the signal colour, and a later keep clears it", async () => {
    let fail = true;
    const api = vi.fn(async (_m: string, path: string) => {
      if (path === "/v1/lambda") return { status: 200, json: status({ servings: [serving({ idle_ends_at: new Date(NOW + 300000).toISOString() })], billing: { count: 1, cents_per_hour: 109, spent_cents: 1, gpu: "A6000", idle_ends_at: new Date(NOW + 300000).toISOString(), kept_for_paused: false, unknown: false } }) };
      return fail ? { status: 502, json: { error: "lambda_error" } } : { status: 200, json: {} };
    });
    mockKlass({ api });
    render(top());
    fireEvent.click(await screen.findByRole("button", { name: "더 켜 두기" }));
    const msg = await screen.findByText("켜 두지 못했습니다.");
    expect(msg).toHaveClass("sig");
    fail = false;
    fireEvent.click(screen.getByRole("button", { name: "더 켜 두기" }));
    await waitFor(() => expect(screen.queryByText("켜 두지 못했습니다.")).toBeNull());
  });

  it("unknown says why, from the Lambda state", async () => {
    const unknown = { count: 1, cents_per_hour: 109, spent_cents: 1, gpu: "A6000", idle_ends_at: null, kept_for_paused: false, unknown: true };
    setup(status({ lambda: "unreachable", billing: unknown }));
    const { unmount } = render(top());
    expect(await screen.findByText("상태 모름: Lambda에 닿지 않습니다")).toBeInTheDocument();
    unmount();
    setup(status({ lambda: "key_rejected", billing: unknown }));
    const r2 = render(top());
    expect(await screen.findByText("상태 모름: Lambda 키가 거부됐습니다")).toBeInTheDocument();
    r2.unmount();
    setup(status({ lambda: "blocked", billing: unknown }));
    const rb = render(top());
    expect(await screen.findByText("상태 모름: Lambda Cloud가 요청을 막았습니다")).toBeInTheDocument();
    rb.unmount();
    setup(status({ lambda: "no_key", billing: unknown }));
    const r3 = render(top());
    expect(await screen.findByText("상태 모름: Lambda 키가 없습니다")).toBeInTheDocument();
    r3.unmount();
    setup(status({ lambda: "ok", billing: unknown }));
    render(top());
    expect(await screen.findByText("상태 모름")).toBeInTheDocument();
  });
});
