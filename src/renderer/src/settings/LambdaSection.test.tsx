import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { LambdaStatusProvider } from "../lambda/LambdaStatus";
import type { LambdaSettings, LambdaStatus, ServingView } from "../lambda/types";
import { mockKlass } from "../test-utils";
import { LambdaSection } from "./LambdaSection";
import { Settings } from "./Settings";

const serving = (over: Partial<ServingView> = {}): ServingView => ({
  id: "sv_1", endpoint_id: "ep_l1", repo: null, instance_type: "gpu_1x_a6000", gpu: "A6000", gpus: 1, region: "us-west-1",
  price_cents_per_hour: 109, state: "ready", step: 7, steps: [], reason: null, billable: true, spent_cents: 240,
  first_healthy: "x", idle_ends_at: null, kept_for_paused: false, in_use: false, probe_id: null, download: null, log_tail: null, ...over,
});
const SETTINGS: LambdaSettings = { idle_minutes: 20, quit_with_runs: "keep", watchdog: true, watchdog_hours: 12 };
const row = (name: string) => screen.getByText(name).closest("[data-row]") as HTMLElement;

function setup(over: Partial<LambdaStatus> = {}, apiOver?: (m: string, p: string) => { status: number; json: unknown } | undefined, extra: Record<string, unknown> = {}) {
  const s = { key: true, settings: SETTINGS, servings: [serving()], ssh_fingerprint: "SHA256:abcDEF123", notices: [], billing: null, ...over } as LambdaStatus;
  const api = vi.fn(async (m: string, path: string, body?: unknown) => {
    const o = apiOver?.(m, path);
    if (o) return o;
    if (path === "/v1/lambda") return { status: 200, json: s };
    if (path === "/v1/lambda/settings") return { status: 200, json: { ...s.settings, ...(body as object) } };
    if (path === "/v1/sandbox") return { status: 200, json: { docker: { state: "missing" } } };
    return { status: 200, json: { engine_version: "e", set: { id: "klass-injection", version: "4.3.1" }, probe_version: "p", python: "3" } };
  });
  const k = mockKlass({ api, ...extra });
  render(<LambdaStatusProvider><LambdaSection /></LambdaStatusProvider>);
  return { api, k };
}
const settingsCall = (api: ReturnType<typeof vi.fn>) => api.mock.calls.filter((c) => c[1] === "/v1/lambda/settings").map((c) => [c[0], c[2]]);

describe("LambdaSection", () => {
  it("lists the billing instances with their state, price and spend", async () => {
    setup({ servings: [serving(), serving({ id: "sv_2", billable: false, state: "ended" })] });
    const r = await screen.findByText("A6000");
    const li = r.closest("li") as HTMLElement;
    expect(within(li).getByText("us-west-1")).toBeInTheDocument();
    expect(within(li).getByText("켜짐")).toBeInTheDocument();
    expect(within(li).getByText("시간당 $1.09")).toBeInTheDocument();
    expect(within(li).getByText("약 $2.40")).toBeInTheDocument();
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
  });

  it("an instance's 종료 stops it, and a refused terminate shows why", async () => {
    const { api } = setup({}, (m, p) => (m === "DELETE" ? { status: 502, json: { error: "terminate_failed" } } : undefined));
    fireEvent.click(within((await screen.findByText("A6000")).closest("li") as HTMLElement).getByRole("button", { name: "종료" }));
    await waitFor(() => expect(api).toHaveBeenCalledWith("DELETE", "/v1/lambda/servings/sv_1", undefined));
    expect(await screen.findByText(/Lambda가 종료 요청을 받지 않았습니다/)).toBeInTheDocument();
  });

  it("settings save each choice", async () => {
    const { api } = setup();
    await screen.findByText("A6000");
    const idle = row("실행이 끝나면");
    fireEvent.click(within(idle).getByRole("button", { name: "켜 둠" }));
    await waitFor(() => expect(settingsCall(api)).toContainEqual(["POST", { idle_minutes: null }]));
    fireEvent.click(within(idle).getByRole("button", { name: "10분" }));
    await waitFor(() => expect(settingsCall(api)).toContainEqual(["POST", { idle_minutes: 10 }]));
    fireEvent.click(within(row("실행 중에 앱을 닫으면")).getByRole("button", { name: "종료" }));
    await waitFor(() => expect(settingsCall(api)).toContainEqual(["POST", { quit_with_runs: "terminate" }]));
    const limit = row("앱의 신호가 끊긴 뒤 종료까지");
    fireEvent.click(within(limit).getByRole("button", { name: "제한 없음" }));
    await waitFor(() => expect(settingsCall(api)).toContainEqual(["POST", { watchdog_hours: null }]));
    fireEvent.click(within(limit).getByRole("button", { name: "48시간" }));
    await waitFor(() => expect(settingsCall(api)).toContainEqual(["POST", { watchdog_hours: 48 }]));
    expect(api.mock.calls.some((c) => c[0] === "PUT" && c[1] === "/v1/lambda/settings")).toBe(false);
  });

  it("the watchdog off hides the limit and says to end it by hand", async () => {
    const { api } = setup();
    await screen.findByText("A6000");
    expect(screen.getByText("Lambda 키를 인스턴스에 둡니다")).toBeInTheDocument();
    fireEvent.click(within(row("자동 종료 장치")).getByRole("button", { name: "끄기" }));
    await waitFor(() => expect(settingsCall(api)).toContainEqual(["POST", { watchdog: false }]));
    expect(await screen.findByText("돌아오지 못하면 Lambda 대시보드에서 직접 종료하세요.")).toBeInTheDocument();
    expect(screen.queryByText("앱의 신호가 끊긴 뒤 종료까지")).toBeNull();
  });

  it("an orphan is listed with 앱 기록에 없음 and its 종료 terminates the instance", async () => {
    const orphan = { id: "orphan-i-9", kind: "orphan", serving_id: null, instance_id: "i-9", instance_type: "gpu_1x_a6000", gpu: "A6000", price_cents_per_hour: 109, minutes_closed: null, spent_closed_cents: null, spent_total_cents: null, hours_limit: null };
    const { api } = setup({ servings: [], notices: [orphan] as never });
    const li = (await screen.findByText("앱 기록에 없음")).closest("li") as HTMLElement;
    expect(within(li).getByText("A6000")).toBeInTheDocument();
    expect(within(li).getByText("시간당 $1.09")).toBeInTheDocument();
    expect(within(li).getByText("—")).toBeInTheDocument();
    expect(screen.queryByText("켜져 있는 인스턴스가 없습니다")).toBeNull();
    fireEvent.click(within(li).getByRole("button", { name: "종료" }));
    await waitFor(() => expect(api).toHaveBeenCalledWith("DELETE", "/v1/lambda/instances/i-9", undefined));
  });

  it("an orphan already ended outside the app leaves the list when its terminate says instance_not_found", async () => {
    const orphan = { id: "orphan-i-9", kind: "orphan", serving_id: null, instance_id: "i-9", instance_type: "gpu_1x_a6000", gpu: "A6000", price_cents_per_hour: 109, minutes_closed: null, spent_closed_cents: null, spent_total_cents: null, hours_limit: null };
    const { api } = setup({ servings: [], notices: [orphan] as never }, (m, p) =>
      p === "/v1/lambda/instances/i-9" ? { status: 404, json: { error: "instance_not_found" } }
        : p === "/v1/lambda/notices/orphan-i-9" ? { status: 404, json: { error: "notice_not_found" } } : undefined);
    fireEvent.click(within((await screen.findByText("앱 기록에 없음")).closest("li") as HTMLElement).getByRole("button", { name: "종료" }));
    await waitFor(() => expect(api).toHaveBeenCalledWith("DELETE", "/v1/lambda/notices/orphan-i-9", undefined));
    await waitFor(() => expect(screen.queryByText("앱 기록에 없음")).toBeNull());
    expect(screen.getByText("켜져 있는 인스턴스가 없습니다")).toBeInTheDocument();
    expect(screen.queryByText(/찾을 수 없습니다/)).toBeNull();
  });

  it("shows the SSH fingerprint, or nothing before the first launch", async () => {
    setup();
    expect(await screen.findByText("SHA256:abcDEF123")).toBeInTheDocument();
  });

  it("a section with no instances says so", async () => {
    setup({ servings: [], ssh_fingerprint: null });
    expect(await screen.findByText("켜져 있는 인스턴스가 없습니다")).toBeInTheDocument();
    expect(screen.queryByText("SSH 키 지문")).toBeNull();
  });
});

describe("Settings Lambda key", () => {
  it("refused Lambda key delete shows the hint", async () => {
    const setSecret = vi.fn(async () => { throw new Error("Error invoking remote method 'secrets:set': Error: lambda_instance_on"); });
    mockKlass({ setSecret, secretStatus: vi.fn(async () => ({ openrouter: false, lambda: true, huggingface: false })) });
    render(<Settings />);
    const r = (await screen.findByText("Lambda 키")).closest("[data-row]") as HTMLElement;
    fireEvent.click(await within(r).findByRole("button", { name: "지우기" }));
    expect(await within(r).findByText("먼저 인스턴스를 종료하세요")).toBeInTheDocument();
    expect(within(r).queryByText("키를 저장하지 못했습니다.")).toBeNull();
  });

  it("another failure of the Lambda key keeps the plain message", async () => {
    const setSecret = vi.fn(async () => { throw new Error("boom"); });
    mockKlass({ setSecret, secretStatus: vi.fn(async () => ({ openrouter: false, lambda: true, huggingface: false })) });
    render(<Settings />);
    const r = (await screen.findByText("Lambda 키")).closest("[data-row]") as HTMLElement;
    fireEvent.click(await within(r).findByRole("button", { name: "지우기" }));
    expect(await within(r).findByText("키를 저장하지 못했습니다.")).toBeInTheDocument();
  });
});
