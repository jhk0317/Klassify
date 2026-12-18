import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { LambdaStatusProvider } from "../lambda/LambdaStatus";
import type { LambdaNotice, LambdaStatus, ServingView } from "../lambda/types";
import { mockKlass } from "../test-utils";
import { LambdaNotices } from "./LambdaNotices";

const notice = (over: Partial<LambdaNotice>): LambdaNotice => ({
  id: "n1", kind: "kept_while_closed", serving_id: "sv_1", instance_id: "i-1", instance_type: "gpu_1x_a6000", gpu: "A6000",
  price_cents_per_hour: 109, minutes_closed: 552, spent_closed_cents: 1002.8, spent_total_cents: 1002.8, hours_limit: null, ...over,
});
const serving = (over: Partial<ServingView> = {}): ServingView => ({
  id: "sv_1", endpoint_id: "ep_l1", repo: null, instance_type: "gpu_1x_a6000", gpu: "A6000", gpus: 1, region: "us-west-1",
  price_cents_per_hour: 109, state: "ready", step: 7, steps: [], reason: null, billable: true, spent_cents: 0,
  first_healthy: null, idle_ends_at: null, kept_for_paused: false, in_use: false, probe_id: null, download: null, log_tail: null, ...over,
});
function setup(notices: LambdaNotice[], servings: ServingView[] = [], dismissStatus = 200) {
  const s = { notices, servings } as unknown as LambdaStatus;
  const api = vi.fn(async (m: string, path: string) => {
    if (path === "/v1/lambda") return { status: 200, json: s };
    if (m === "DELETE" && path.startsWith("/v1/lambda/notices/")) return dismissStatus === 200 ? { status: 204, json: null } : { status: 404, json: { error: "notice_not_found" } };
    return { status: 200, json: {} };
  });
  mockKlass({ api });
  render(<LambdaStatusProvider><LambdaNotices /></LambdaStatusProvider>);
  return api;
}

describe("LambdaNotices", () => {
  it("notice amounts", async () => {
    setup([notice({})], [serving()]);
    expect(await screen.findByText("앱이 닫혀 있는 동안 Lambda 인스턴스가 9시간 12분 켜져 있었습니다. 그동안 약 $10.03, 지금까지 약 $10.03.")).toBeInTheDocument();
  });

  it("kept notice offers 종료 only while the serving still bills, and stops that serving", async () => {
    const api = setup([notice({})], [serving()]);
    fireEvent.click(await screen.findByRole("button", { name: "종료" }));
    await waitFor(() => expect(api).toHaveBeenCalledWith("DELETE", "/v1/lambda/servings/sv_1", undefined));
  });

  it("kept notice has no 종료 once the serving is gone", async () => {
    setup([notice({})], [serving({ billable: false, state: "ended" })]);
    await screen.findByText(/9시간 12분/);
    expect(screen.queryByRole("button", { name: "종료" })).toBeNull();
  });

  it("watchdog and pending notices", async () => {
    setup([notice({ id: "n2", kind: "watchdog_ended", hours_limit: 12 }), notice({ id: "n3", kind: "terminated_pending" })]);
    expect(await screen.findByText("앱이 닫혀 있는 동안 12시간이 지나 인스턴스가 스스로 종료됐습니다.")).toBeInTheDocument();
    expect(screen.getByText("지난번에 종료하지 못한 Lambda 인스턴스를 종료했습니다.")).toBeInTheDocument();
  });

  it("orphan notice terminates by instance id", async () => {
    const api = setup([notice({ id: "n4", kind: "orphan", serving_id: null, instance_id: "i-orphan" })]);
    expect(await screen.findByText(/A6000/)).toHaveTextContent("앱 기록에 없는 Lambda 인스턴스가 켜져 있습니다. A6000 시간당 $1.09");
    expect(screen.queryByRole("button", { name: "닫기" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "종료" }));
    await waitFor(() => expect(api).toHaveBeenCalledWith("DELETE", "/v1/lambda/instances/i-orphan", undefined));
  });

  it("닫기 dismisses, and a missing notice counts as dismissed", async () => {
    const api = setup([notice({ id: "n5", kind: "terminated_pending" })], [], 404);
    fireEvent.click(await screen.findByRole("button", { name: "닫기" }));
    await waitFor(() => expect(api).toHaveBeenCalledWith("DELETE", "/v1/lambda/notices/n5", undefined));
    await waitFor(() => expect(screen.queryByText(/지난번에/)).toBeNull());
  });

  it("a kept notice with no amounts says so and prints no dollars", async () => {
    setup([notice({ minutes_closed: null, spent_closed_cents: null, spent_total_cents: null })], [serving({ billable: false, state: "ended" })]);
    const t = await screen.findByText(/언제 종료됐는지 알 수 없어/);
    expect(t).toHaveTextContent("앱이 닫혀 있는 동안 Lambda 인스턴스가 종료됐습니다. 언제 종료됐는지 알 수 없어, 비용은 Lambda 대시보드에서 확인하세요.");
    expect(t.textContent).not.toContain("$");
  });

  it("an orphan with no price shows no 시간당", async () => {
    setup([notice({ id: "n6", kind: "orphan", serving_id: null, instance_id: "i-2", price_cents_per_hour: null })]);
    const t = await screen.findByText(/앱 기록에 없는/);
    expect(t.textContent).not.toContain("시간당");
    expect(t.textContent).not.toContain("$");
  });

  it("an orphan already ended outside the app is cleared when its terminate says instance_not_found", async () => {
    const orphan = notice({ id: "orphan-i-3", kind: "orphan", serving_id: null, instance_id: "i-3" });
    const s = { notices: [orphan], servings: [] } as unknown as LambdaStatus;
    const api = vi.fn(async (m: string, path: string) => {
      if (path === "/v1/lambda") return { status: 200, json: s };
      if (path === "/v1/lambda/instances/i-3") return { status: 404, json: { error: "instance_not_found" } };
      if (path.startsWith("/v1/lambda/notices/")) return { status: 404, json: { error: "notice_not_found" } };
      return { status: 200, json: {} };
    });
    mockKlass({ api });
    render(<LambdaStatusProvider><LambdaNotices /></LambdaStatusProvider>);
    fireEvent.click(await screen.findByRole("button", { name: "종료" }));
    await waitFor(() => expect(api).toHaveBeenCalledWith("DELETE", "/v1/lambda/notices/orphan-i-3", undefined));
    await waitFor(() => expect(screen.queryByText(/앱 기록에 없는/)).toBeNull());
    expect(screen.queryByText(/찾을 수 없습니다/)).toBeNull();
  });
});
