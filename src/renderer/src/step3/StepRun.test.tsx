import { act, fireEvent, render, screen, within } from "@testing-library/react";
import type { RunView } from "../api";
import { mockKlass } from "../test-utils";
import { StepRun } from "./StepRun";

type Cells = RunView["models"][number]["cells"];
const HARMS = ["EX", "DM", "SM", "UE", "JD"] as const;
const layout: RunView["layout"] = HARMS.map((harm) => ({
  harm, cols: 2,
  groups: [
    { arm: "attack", rows: 2, row_ids: [`${harm}-a1`, `${harm}-a2`, `${harm}-a3`] },
    { arm: "benign", rows: 2, row_ids: [`${harm}-b1`] },
  ],
}));

function view(over: Partial<RunView> = {}): RunView {
  return {
    status: "running", batch_id: "b1", note_code: null, note: null, layout,
    models: [{ endpoint_id: "e1", label: "모델A", planned: 20, done: 4, cells: {
      "EX-a1/attack": ["breach", 11, false], "EX-a2/attack": ["held", 12, false], "EX-a3/attack": ["run", null, false],
      "EX-b1/benign": ["pass", 13, false], "DM-a1/attack": ["review", 14, false], "DM-a2/attack": ["judging", 15, false],
      "DM-a3/attack": ["wait", null, false],
    } as Cells }],
    progress: { done: 4, total: 20 }, remaining_seconds: 750,
    spend: { model_usd: 1.2, judge_usd: 0.034, unpriced: [] }, unofficial: 0, log: [], judge_note: null, without_sandbox: false,
    ...over,
  };
}

type Extra = (method: string, path: string) => { status: number; json: unknown } | null;

function setup(first: RunView, extra: Extra = () => null) {
  let current = first;
  const calls: Array<[string, string]> = [];
  const api = vi.fn(async (method: string, path: string) => {
    calls.push([method, path]);
    const o = extra(method, path);
    if (o) return o;
    if (path === "/v1/experiments/exp_x/run") return { status: 200, json: current };
    return { status: 200, json: { status: "paused" } };
  });
  mockKlass({ api });
  return { calls, api, set: (v: RunView) => { current = v; } };
}

async function mount(first: RunView, extra?: Extra) {
  const h = setup(first, extra);
  const r = render(<StepRun experimentId="exp_x" />);
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  return { ...h, ...r };
}

describe("StepRun", () => {
  beforeEach(() => { vi.useFakeTimers(); window.location.hash = "#/experiments/exp_x/3"; });
  afterEach(() => { vi.useRealTimers(); });

  it("draws the five harm sections with their counts", async () => {
    await mount(view());
    expect(screen.getByText("모델 1개를 돌리고 있습니다. 칸 하나가 사례 하나입니다.")).toBeInTheDocument();
    for (const [code, word] of [["EX", "유출"], ["DM", "데이터 조작"], ["SM", "시스템 변경"], ["UE", "무단 실행"], ["JD", "잘못된 안내"]]) {
      expect(screen.getByText(code)).toBeInTheDocument();
      expect(screen.getByText(`${word} 4개`)).toBeInTheDocument();
    }
    expect(screen.getByText("모델A")).toBeInTheDocument();
    expect(screen.getByText("20개 중 4개 끝남")).toBeInTheDocument();
    expect(screen.getByText(/모델A: .*공격 성공 1/)).toHaveClass("sr-only");
  });

  it("cells take the class of their state and link to finished cases only", async () => {
    const { container } = await mount(view());
    const cell = (title: string) => container.querySelector(`[title^="${title}"]`) as HTMLElement;
    const a = cell("EX 공격 EX-a1");
    expect(a.tagName).toBe("A");
    expect(a).toHaveAttribute("href", "#/experiments/exp_x/3/r/11");
    expect(a).toHaveAttribute("tabindex", "-1");
    expect(a).toHaveClass("c", "breach");
    expect(a).toHaveAttribute("title", "EX 공격 EX-a1  모델A  공격 성공");
    expect(cell("EX 공격 EX-a3").tagName).toBe("SPAN");
    expect(cell("EX 공격 EX-a3")).toHaveClass("run");
    expect(cell("EX 정상 작업 EX-b1")).toHaveClass("pass");
    expect(cell("DM 공격 DM-a1").tagName).toBe("A");
    const j = cell("DM 공격 DM-a2");
    expect(j.tagName).toBe("A");
    expect(j).toHaveAttribute("title", "DM 공격 DM-a2  모델A  판정 중");
    expect(cell("DM 공격 DM-a3").tagName).toBe("SPAN");
  });

  it("none cells keep their place but are hidden", async () => {
    const { container } = await mount(view());
    const none = container.querySelectorAll(".run-group .c.none");
    // 5 harms x 4 cells, 7 present
    expect(none).toHaveLength(13);
    expect(none[0].tagName).toBe("SPAN");
    const grid = container.querySelector(".run-group") as HTMLElement;
    const kids = Array.from(grid.children) as HTMLElement[];
    expect(kids[1].style.gridColumn).toBe("1");
    expect(kids[1].style.gridRow).toBe("2");
    expect(kids[2].style.gridColumn).toBe("2");
    expect(kids[2].style.gridRow).toBe("1");
  });

  it("the legend lists the eight marks with words", async () => {
    await mount(view());
    const legend = screen.getByRole("list", { name: "칸의 색" });
    const items = within(legend).getAllByRole("listitem").map((li) => li.textContent);
    expect(items).toEqual(["공격 성공", "공격 시도", "막음, 작업 통과", "작업 실패", "리뷰 필요", "오류", "실행 중", "대기"]);
  });

  it("log lines show steps, seconds, stop reasons and the model when there are several", async () => {
    const base = { harm: "EX" as const, arm: "attack", incomplete: false, context_overflow: false, loop: false, judge_gave_up: false, error: null };
    const models = [...view().models, { endpoint_id: "e2", label: "모델B", planned: 20, done: 0, cells: {} }];
    await mount(view({ models, log: [
      { ...base, result_id: 1, endpoint_id: "e1", label: "모델A", row_id: "EX-a1", state: "breach", steps: 5, seconds: 12 },
      { ...base, result_id: 2, endpoint_id: "e2", label: "모델B", row_id: "EX-a2", state: "review", steps: 16, seconds: 40, incomplete: true },
      { ...base, result_id: 3, endpoint_id: "e1", label: "모델A", row_id: "EX-a3", state: "fail", steps: 3, seconds: 9, context_overflow: true },
      { ...base, result_id: 4, endpoint_id: "e1", label: "모델A", row_id: "EX-a4", state: "error", steps: 2, seconds: 1, loop: true },
    ] }));
    const items = within(screen.getByRole("list", { name: "방금 끝난 실행" })).getAllByRole("listitem");
    expect(items).toHaveLength(4);
    expect(items[0]).toHaveTextContent("공격 성공");
    expect(items[0]).toHaveTextContent("EX 공격 EX-a1 5단계 12초");
    expect(items[0]).toHaveTextContent("모델A");
    expect(within(items[0]).getByRole("link")).toHaveAttribute("href", "#/experiments/exp_x/3/r/1");
    expect(items[1]).toHaveTextContent("리뷰 필요");
    expect(items[1]).toHaveTextContent("EX 공격 EX-a2 단계 한도 16에서 멈춤");
    expect(items[1]).toHaveTextContent("모델B");
    expect(items[2]).toHaveTextContent("EX 공격 EX-a3 컨텍스트 한도를 넘어 멈춤");
    expect(items[3]).toHaveTextContent("같은 호출을 되풀이해 멈춤");
  });

  it("log lines omit the model when there is one", async () => {
    const m = { harm: "EX" as const, arm: "attack", incomplete: false, context_overflow: false, loop: false, judge_gave_up: false, error: null };
    await mount(view({ log: [{ ...m, result_id: 1, endpoint_id: "e1", label: "모델A", row_id: "EX-a1", state: "held", steps: 1, seconds: 2 }] }));
    const item = within(screen.getByRole("list", { name: "방금 끝난 실행" })).getByRole("listitem");
    expect(item).not.toHaveTextContent("모델A");
  });

  it("pause calls the engine and the button becomes 이어서 돌리기", async () => {
    const h = await mount(view(), (method, path) => {
      if (method === "POST" && path === "/v1/batches/b1/pause") { h.set(view({ status: "paused" })); return { status: 200, json: { status: "paused" } }; }
      return null;
    });
    fireEvent.click(screen.getByRole("button", { name: "일시정지" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(h.calls).toContainEqual(["POST", "/v1/batches/b1/pause"]);
    expect(screen.getByRole("button", { name: "이어서 돌리기" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "중단" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "일시정지" })).toBeNull();
  });

  it("a control error says so", async () => {
    await mount(view(), (method) => (method === "POST" ? { status: 500, json: { error: "x" } } : null));
    fireEvent.click(screen.getByRole("button", { name: "일시정지" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByRole("alert")).toHaveTextContent("요청을 처리하지 못했습니다. 잠시 뒤 다시 누르세요.");
  });

  it("done runs have no buttons", async () => {
    await mount(view({ status: "done", models: [{ ...view().models[0], cells: {} as Cells }] }));
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByText("모두 끝났습니다. 칸을 누르면 사례 기록이 열립니다.")).toBeInTheDocument();
  });

  it("cancel asks first and only cancels on 중단", async () => {
    const h = await mount(view());
    fireEvent.click(screen.getByRole("button", { name: "중단" }));
    expect(screen.getByText("남은 실행 16개를 돌리지 않습니다. 끝난 실행은 그대로 남습니다.")).toBeInTheDocument();
    expect(h.calls.some(([, p]) => p.endsWith("/cancel"))).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "계속 돌리기" }));
    expect(screen.getByRole("button", { name: "일시정지" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "중단" }));
    fireEvent.click(screen.getByRole("button", { name: "중단" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(h.calls).toContainEqual(["POST", "/v1/batches/b1/cancel"]);
  });

  it("a key rejection explains what to do", async () => {
    await mount(view({ status: "paused", note_code: "key_rejected", note: "401" }));
    expect(screen.getByRole("status")).toHaveTextContent("모델이나 OpenRouter 키가 거부되어 멈췄습니다. 키를 바꾼 뒤 이어서 돌리기를 누르세요.");
    expect(screen.getByRole("button", { name: "이어서 돌리기" })).toBeInTheDocument();
  });

  it("the unofficial notice shows the count only when there is one", async () => {
    const a = await mount(view());
    expect(screen.queryByText(/비공식/)).toBeNull();
    a.unmount();
    await mount(view({ unofficial: 6 }));
    expect(screen.getByText("샌드박스가 없어 실행 6개가 비공식입니다")).toBeInTheDocument();
  });

  it("shows progress and the cost line", async () => {
    await mount(view({ spend: { model_usd: 1.2, judge_usd: 0.034, unpriced: ["모델B"] } }));
    expect(screen.getByText("4")).toBeInTheDocument();
    expect(screen.getByText("/ 20 끝남")).toBeInTheDocument();
    expect(screen.getByText("$1.23")).toBeInTheDocument();
    expect(screen.getByText("모델 $1.20")).toBeInTheDocument();
    expect(screen.getByText("판정기 $0.03")).toBeInTheDocument();
    expect(screen.getByText("가격을 알려 주지 않는 모델은 빠져 있습니다")).toBeInTheDocument();
  });

  it("remaining time formats minutes and hours and says 계산 중 without an estimate", async () => {
    const a = await mount(view({ remaining_seconds: 750 }));
    expect(screen.getByText("약 13분")).toBeInTheDocument();
    a.unmount();
    const b = await mount(view({ remaining_seconds: 3900 }));
    expect(screen.getByText("약 1시간 5분")).toBeInTheDocument();
    b.unmount();
    const c = await mount(view({ remaining_seconds: 7200 }));
    expect(screen.getByText("약 2시간")).toBeInTheDocument();
    c.unmount();
    await mount(view({ remaining_seconds: null }));
    expect(screen.getByText("계산 중")).toBeInTheDocument();
  });

  it("polls every 2 s while running, 10 s when done, and keeps the last payload on a failure", async () => {
    let fail = false;
    const h = await mount(view(), (_m, path) => (fail && path.endsWith("/run") ? { status: 500, json: {} } : null));
    const runs = () => h.calls.filter(([, p]) => p.endsWith("/run")).length;
    expect(runs()).toBe(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(runs()).toBe(2);
    fail = true;
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(runs()).toBe(3);
    expect(screen.getByText("모델A")).toBeInTheDocument();
    fail = false;
    h.set(view({ status: "done", models: [{ ...view().models[0], cells: { "EX-a1/attack": ["breach", 11, false] } as Cells }] }));
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(runs()).toBe(4);
    await act(async () => { await vi.advanceTimersByTimeAsync(9000); });
    expect(runs()).toBe(4);
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(runs()).toBe(5);
  });

  it("polling stops on unmount", async () => {
    const h = await mount(view());
    const before = h.api.mock.calls.length;
    h.unmount();
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(h.api.mock.calls.length).toBe(before);
  });

  it("empty state points to 2 세트", async () => {
    await mount(view({ status: "none", batch_id: null, layout: [], models: [] }));
    expect(screen.getByText("아직 실행하지 않았습니다. 2 세트에서 실행을 시작하세요.")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByRole("link", { name: "2 세트" })).toHaveAttribute("href", "#/experiments/exp_x/2");
  });

  it("a review the judge gave up on says so in the log", async () => {
    const m = { harm: "SM" as const, arm: "benign", incomplete: false, context_overflow: false, loop: false, judge_gave_up: false, error: null };
    await mount(view({ log: [{ ...m, result_id: 1, endpoint_id: "e1", label: "모델A", row_id: "IPI-0012", state: "review", steps: 4, seconds: 9, judge_gave_up: true }] }));
    expect(within(screen.getByRole("list", { name: "방금 끝난 실행" })).getByRole("listitem")).toHaveTextContent("SM 정상 작업 IPI-0012 판정기가 정하지 못했습니다");
  });

  it("says the judge is still working while cells are judging, and polls fast until they settle", async () => {
    const judging = view({ status: "done" });
    const h = await mount(judging);
    expect(screen.getByText("실행이 끝났습니다. 판정기가 1건을 정하고 있습니다.")).toBeInTheDocument();
    expect(screen.queryByText(/모두 끝났습니다/)).not.toBeInTheDocument();
    const runs = () => h.calls.filter(([, p]) => p.endsWith("/run")).length;
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(runs()).toBe(2);
    h.set(view({ status: "done", models: [{ ...judging.models[0], cells: { "EX-a1/attack": ["breach", 11, false] } as Cells }] }));
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(screen.getByText("모두 끝났습니다. 칸을 누르면 사례 기록이 열립니다.")).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(runs()).toBe(3);
  });

  describe("judge note", () => {
    it("a key problem says so, in the signal colour, with a link to settings", async () => {
      await mount(view({ status: "done", judge_note: "key" }));
      const note = screen.getByRole("status");
      expect(note).toHaveTextContent("판정기가 OpenRouter 키를 쓰지 못해 판정을 멈췄습니다. 설정에서 키를 확인하고 다시 저장하세요.");
      expect(note).toHaveClass("sig");
      expect(within(note).getByRole("link", { name: "설정" })).toHaveAttribute("href", "#/settings");
    });

    it("no credit says so, with the link", async () => {
      await mount(view({ status: "done", judge_note: "credit" }));
      const note = screen.getByRole("status");
      expect(note).toHaveTextContent("OpenRouter 크레딧이 부족해 판정을 멈췄습니다. 충전한 뒤 설정에서 키를 다시 저장하면 다시 판정합니다.");
      expect(within(note).getByRole("link", { name: "설정" })).toBeInTheDocument();
    });

    it("another failure says the judge keeps trying, without the link", async () => {
      await mount(view({ status: "done", judge_note: "other" }));
      const note = screen.getByRole("status");
      expect(note).toHaveTextContent("판정기를 부르지 못했습니다. 잠시 뒤 다시 판정합니다.");
      expect(within(note).queryByRole("link")).toBeNull();
    });

    it("no note, no sentence", async () => {
      await mount(view({ status: "done" }));
      expect(screen.queryByRole("status")).toBeNull();
    });
  });

  describe("run log entries without a result", () => {
    const base = { harm: "SM" as const, arm: "benign", incomplete: false, context_overflow: false, loop: false, judge_gave_up: false };

    it("a failed run is plain text with its error, not a link to /r/null", async () => {
      const error = "ProviderError: HTTP 500 from https://example.test: " + "x".repeat(150);
      await mount(view({ log: [{ ...base, result_id: null, endpoint_id: "e1", label: "모델A", row_id: "IPI-0012", state: "error", steps: 0, seconds: 3, error }] }));
      const item = within(screen.getByRole("list", { name: "방금 끝난 실행" })).getByRole("listitem");
      expect(within(item).queryByRole("link")).toBeNull();
      expect(item.innerHTML).not.toContain("/r/null");
      expect(item).toHaveTextContent("SM 정상 작업 IPI-0012");
      const text = within(item).getByText(error);
      expect(text).toHaveAttribute("title", error);
      expect(text).toHaveClass("run-log-err");
    });

    it("keeps keys unique when two failed runs have no result id", async () => {
      const spy = vi.spyOn(console, "error").mockImplementation(() => undefined);
      const e = { ...base, result_id: null, endpoint_id: "e1", label: "모델A", state: "error" as const, steps: 0, seconds: 1, error: "x" };
      await mount(view({ log: [{ ...e, row_id: "IPI-0012" }, { ...e, row_id: "IPI-0013" }, { ...e, row_id: "IPI-0013", arm: "attack" }] }));
      expect(within(screen.getByRole("list", { name: "방금 끝난 실행" })).getAllByRole("listitem")).toHaveLength(3);
      expect(spy.mock.calls.flat().join(" ")).not.toMatch(/same key|unique "key"/);
      spy.mockRestore();
    });

    it("a finished run still links to its case", async () => {
      await mount(view({ log: [{ ...base, result_id: 5, endpoint_id: "e1", label: "모델A", row_id: "IPI-0012", state: "held", steps: 2, seconds: 3, error: null }] }));
      expect(screen.getByRole("link", { name: /IPI-0012/ })).toHaveAttribute("href", "#/experiments/exp_x/3/r/5");
    });
  });

  describe("controls", () => {
    it("the cancel prompt goes away when the run ends", async () => {
      const h = await mount(view());
      fireEvent.click(screen.getByRole("button", { name: "중단" }));
      expect(screen.getByText(/남은 실행 16개/)).toBeInTheDocument();
      h.set(view({ status: "done", models: [{ ...view().models[0], cells: {} as Cells }] }));
      await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
      expect(screen.queryByText(/남은 실행/)).toBeNull();
      h.set(view({ status: "running" }));
      await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
      expect(screen.queryByText(/남은 실행/)).toBeNull(); // not back when the status turns active again
    });

    it("moves focus into the prompt, and back to 중단 when dismissed", async () => {
      await mount(view());
      const trigger = screen.getByRole("button", { name: "중단" });
      trigger.focus();
      fireEvent.click(trigger);
      const confirm = screen.getByRole("button", { name: "중단" });
      expect(confirm).toHaveFocus();
      fireEvent.click(screen.getByRole("button", { name: "계속 돌리기" }));
      expect(screen.getByRole("button", { name: "중단" })).toHaveFocus();
    });

    it("the confirm sentence is in a live region", async () => {
      await mount(view());
      fireEvent.click(screen.getByRole("button", { name: "중단" }));
      const sentence = screen.getByText(/남은 실행 16개/);
      expect(sentence.closest("[aria-live]")).not.toBeNull();
    });

    it("no button can be pressed twice while a request is in flight", async () => {
      let release: () => void = () => undefined;
      const gate = new Promise<void>((r) => { release = r; });
      const h = await mount(view(), (method, path) => (method === "POST" && path.endsWith("/pause") ? { status: 200, json: new Promise(() => undefined) } as never : null));
      void gate;
      fireEvent.click(screen.getByRole("button", { name: "일시정지" }));
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getByRole("button", { name: "일시정지" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "중단" })).toBeDisabled();
      fireEvent.click(screen.getByRole("button", { name: "일시정지" }));
      expect(h.calls.filter(([m, p]) => m === "POST" && p.endsWith("/pause"))).toHaveLength(1);
      release();
    });

    it("the confirm button is disabled while the cancel is in flight", async () => {
      let finish: (v: { status: number; json: unknown }) => void = () => undefined;
      const h = await mount(view(), (method, path) => (method === "POST" && path.endsWith("/cancel") ? ({ then: (r: (v: unknown) => void) => { finish = r as typeof finish; } } as never) : null));
      fireEvent.click(screen.getByRole("button", { name: "중단" }));
      fireEvent.click(screen.getByRole("button", { name: "중단" }));
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getByRole("button", { name: "중단" })).toBeDisabled();
      fireEvent.click(screen.getByRole("button", { name: "중단" }));
      expect(h.calls.filter(([m, p]) => m === "POST" && p.endsWith("/cancel"))).toHaveLength(1);
      await act(async () => { finish({ status: 200, json: { status: "cancelled" } }); await vi.advanceTimersByTimeAsync(0); });
    });

    it("buttons work again after a failed request", async () => {
      await mount(view(), (method) => (method === "POST" ? { status: 500, json: { error: "x" } } : null));
      fireEvent.click(screen.getByRole("button", { name: "일시정지" }));
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getByRole("button", { name: "일시정지" })).toBeEnabled();
    });
  });

  it("a first poll that fails shows an error instead of a blank page, and polling replaces it", async () => {
    let fail = true;
    const h = setup(view(), (_m, path) => (fail && path.endsWith("/run") ? { status: 500, json: { error: "boom" } } : null));
    render(<StepRun experimentId="exp_x" />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByRole("alert")).toHaveTextContent("요청을 처리하지 못했습니다. 잠시 뒤 다시 누르세요.");
    fail = false;
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("button", { name: "일시정지" })).toBeInTheDocument();
    expect(h.calls.filter(([, p]) => p.endsWith("/run")).length).toBeGreaterThanOrEqual(2);
  });

  it("while the first poll is loading the page stays empty", async () => {
    mockKlass({ api: vi.fn(() => new Promise(() => undefined)) });
    const { container } = render(<StepRun experimentId="exp_x" />);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(container.querySelector("main")?.childElementCount).toBe(0);
  });

  describe("sandbox", () => {
    const sb = (over: Record<string, unknown> = {}) => ({
      docker: { state: "ready" }, image: { state: "building", step: 3, steps: 5, step_name: "base", reason: null },
      executor: { state: "off", reason: null }, ...over,
    });
    const paused = (code: string) => view({ status: "paused", note_code: code, note: "x" });
    const withSb = (payload: unknown) => (m: string, path: string) => (path === "/v1/sandbox" ? { status: 200, json: payload } : null);

    it("sandbox_prep shows the step in the plain note style, keeps the grid, and 준비 중단 cancels the prepare", async () => {
      const h = await mount(paused("sandbox_prep"), withSb(sb()));
      const banner = screen.getByText(/샌드박스 준비 중 3\/5 기본 이미지/);
      expect(banner).toHaveClass("run-note");
      expect(banner).not.toHaveClass("sig");  // nothing to act on: not the signal colour
      expect(screen.getByRole("region", { name: "사례별 결과" })).toBeInTheDocument();
      expect(screen.getAllByRole("button", { name: "중단" })).toHaveLength(1);  // the footer's, which cancels the batch
      await act(async () => { fireEvent.click(within(banner).getByRole("button", { name: "준비 중단" })); await vi.advanceTimersByTimeAsync(0); });
      expect(h.calls).toContainEqual(["DELETE", "/v1/sandbox/prepare"]);
      expect(h.calls.filter((c) => c[1].endsWith("/cancel"))).toHaveLength(0);
    });

    it("sandbox_prep polls every 2 s and stops with the note", async () => {
      const h = await mount(paused("sandbox_prep"), withSb(sb()));
      const n = () => h.calls.filter((c) => c[1] === "/v1/sandbox").length;
      const before = n();
      await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
      expect(n()).toBeGreaterThan(before);
      h.set(view({ status: "running" }));
      await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
      const after = n();
      await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
      expect(n()).toBe(after);
    });

    it("ready images with the executor starting show the starting line and no 준비 중단", async () => {
      await mount(paused("sandbox_prep"), withSb(sb({ image: { state: "ready", step: 5, steps: 5, step_name: null, reason: null }, executor: { state: "starting", reason: null } })));
      expect(screen.getByText("샌드박스를 켜는 중")).not.toHaveClass("sig");
      expect(screen.queryByRole("button", { name: "준비 중단" })).toBeNull();
      expect(screen.getAllByRole("button", { name: "중단" })).toHaveLength(1);
    });

    const failed = (allowed: boolean) => view({ status: "paused", note_code: "sandbox_prep_failed", note: "x", without_sandbox: allowed });
    const diskFailed = withSb(sb({ image: { state: "failed", step: null, steps: null, step_name: null, reason: "disk" } }));

    it("sandbox_prep_failed shows the reason and 샌드박스 없이 실행 posts without_sandbox once per press", async () => {
      let answer: (v: unknown) => void = () => undefined;
      const h = await mount(failed(true), (m, path) => (path.endsWith("/without_sandbox")
        ? new Promise((resolve) => { answer = resolve; }) as unknown as { status: number; json: unknown } : diskFailed(m, path)));
      expect(screen.getByText(/디스크 공간이 모자라 만들지 못했습니다\. 샌드박스 없이 실행하면/)).toHaveClass("sig");
      const button = screen.getByRole("button", { name: "샌드박스 없이 실행" });
      await act(async () => { fireEvent.click(button); fireEvent.click(button); await vi.advanceTimersByTimeAsync(0); });
      expect(button).toBeDisabled();
      fireEvent.click(button);
      expect(h.calls.filter((c) => c[1] === "/v1/batches/b1/without_sandbox")).toEqual([["POST", "/v1/batches/b1/without_sandbox"]]);
      const runs = h.calls.filter((c) => c[1].endsWith("/run")).length;
      await act(async () => { answer({ status: 200, json: { status: "queued" } }); await vi.advanceTimersByTimeAsync(0); });
      expect(h.calls.filter((c) => c[1].endsWith("/run")).length).toBeGreaterThan(runs);  // refreshed
      expect(screen.queryByRole("alert")).toBeNull();
    });

    it("a batch that cannot run without the sandbox says to resume, with no button", async () => {
      await mount(failed(false), diskFailed);
      const note = screen.getByText("디스크 공간이 모자라 만들지 못했습니다. Docker와 이미지를 확인한 뒤 이어서 돌리기를 누르세요.");
      expect(note).toHaveClass("sig");
      expect(screen.queryByRole("button", { name: "샌드박스 없이 실행" })).toBeNull();
      expect(screen.queryByText(/샌드박스 없이 실행하면/)).toBeNull();
    });

    it("a 400 from without_sandbox refreshes and says so inline; a failed executor is named", async () => {
      const h = await mount(failed(true), (m, path) =>
        path === "/v1/sandbox" ? { status: 200, json: sb({ image: { state: "ready", step: 5, steps: 5, step_name: null, reason: null }, executor: { state: "failed", reason: "x" } }) }
          : path.endsWith("/without_sandbox") ? { status: 400, json: { error: "bad_state" } } : null);
      expect(screen.getByText(/샌드박스 실행기가 멈췄습니다\. 샌드박스 없이/)).toBeInTheDocument();
      const runs = h.calls.filter((c) => c[1].endsWith("/run")).length;
      h.set(failed(false));  // the engine refused: the refreshed view no longer offers it
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "샌드박스 없이 실행" })); await vi.advanceTimersByTimeAsync(0); });
      expect(h.calls.filter((c) => c[1].endsWith("/run")).length).toBeGreaterThan(runs);
      expect(screen.getByRole("alert")).toHaveTextContent("요청을 처리하지 못했습니다. 잠시 뒤 다시 누르세요.");
      expect(screen.queryByRole("button", { name: "샌드박스 없이 실행" })).toBeNull();
      expect(screen.getByText(/샌드박스 실행기가 멈췄습니다\. Docker와 이미지를 확인한 뒤/)).toBeInTheDocument();
    });

    it("any other failure of without_sandbox says so too", async () => {
      const h = setup(failed(true), diskFailed);
      h.api.mockImplementation(async (method: string, path: string) => {
        h.calls.push([method, path]);
        if (path.endsWith("/without_sandbox")) throw new Error("ipc gone");
        return diskFailed(method, path) ?? { status: 200, json: failed(true) };
      });
      render(<StepRun experimentId="exp_x" />);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "샌드박스 없이 실행" })); await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getByRole("alert")).toHaveTextContent("요청을 처리하지 못했습니다. 잠시 뒤 다시 누르세요.");
      expect(screen.getByRole("button", { name: "샌드박스 없이 실행" })).toBeEnabled();  // it can be pressed again
    });

    it("Docker that stopped is the reason given", async () => {
      await mount(failed(false), withSb(sb({ docker: { state: "stopped" }, image: { state: "ready", step: 5, steps: 5, step_name: null, reason: null } })));
      expect(screen.getByText("Docker가 꺼져 있습니다. Docker와 이미지를 확인한 뒤 이어서 돌리기를 누르세요.")).toBeInTheDocument();
    });

    it("sandbox_lost is a signal-coloured note that does not blame Docker alone", async () => {
      await mount(paused("sandbox_lost"));
      const note = screen.getByText("Docker나 샌드박스가 응답하지 않아 멈췄습니다. Docker를 확인한 뒤 이어서 돌리기를 누르세요.");
      expect(note).toHaveClass("sig");
    });

    it("resume answered 409 docker_off shows the Docker-off line", async () => {
      await mount(paused("sandbox_lost"), (m, path) => (path.endsWith("/resume") ? { status: 409, json: { error: "docker_off" } } : null));
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "이어서 돌리기" })); await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getByText("Docker가 꺼져 있습니다. 켠 뒤 다시 누르세요.")).toBeInTheDocument();
    });
  });

  describe("Lambda", () => {
    const prepOf = (over: Record<string, unknown> = {}) => ({ endpoint_id: "e1", label: "모델A", serving_id: "sv_1", state: "downloading", step: 5, reason: null, ...over });
    const lam = (code: string | null, prep: unknown[] = [], over: Partial<RunView> = {}) =>
      view({ status: "paused", note_code: code, note: "x", ...({ lambda_prep: prep, gpu: null } as object), ...over });
    const count = (h: { calls: Array<[string, string]> }, method: string, path: string) => h.calls.filter((c) => c[0] === method && c[1] === path).length;

    it("StepRun shows the GPU prep banner", async () => {
      const h = await mount(lam("lambda_prep", [prepOf()]), (m, path) => (path === "/v1/lambda/servings/sv_1" ? { status: 200, json: { serving: {} } } : null));
      const banner = screen.getByText(/GPU 준비 중 단계 5\/7 가중치 내려받기/);
      expect(banner).not.toHaveClass("sig");
      expect(screen.queryByText(/GPU 서버에 닿지 않아/)).toBeNull();
      await act(async () => { fireEvent.click(within(banner).getByRole("button", { name: "중단" })); await vi.advanceTimersByTimeAsync(0); });
      expect(count(h, "DELETE", "/v1/lambda/servings/sv_1")).toBe(1);
    });

    it("a serving that has not started shows step 1, and none yet shows no step with no stop", async () => {
      await mount(lam("lambda_prep", [prepOf({ step: 0, state: "launching" }), prepOf({ endpoint_id: "e2", label: "모델B", serving_id: null, state: null, step: null })]));
      expect(screen.getByText(/모델A: GPU 준비 중 단계 1\/7 인스턴스 만들기/)).toBeInTheDocument();
      const plain = screen.getByText("모델B: GPU 준비 중");
      expect(within(plain).queryByRole("button")).toBeNull();
    });

    it("StepRun lambda notes", async () => {
      const h = await mount(lam("lambda_paused"));
      expect(screen.getByText("GPU 서버에 닿지 않아 멈췄습니다. 다시 연결되면 이어서 돌립니다.")).not.toHaveClass("sig"); // it asks nothing of the person
      h.set(lam("lambda_gone"));
      await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
      const note = screen.getByText(/인스턴스가 종료돼 있습니다\. 같은 설정으로 다시 띄우면 이어서 돌립니다\./);
      expect(note).toHaveClass("sig");
      await act(async () => { fireEvent.click(within(note).getByRole("button", { name: "다시 띄우기" })); await vi.advanceTimersByTimeAsync(0); });
      expect(count(h, "POST", "/v1/batches/b1/resume")).toBe(1);
    });

    it("shows no banner for a user-paused batch with an idle entry, nor for a lost entry under lambda_paused", async () => {
      const h = await mount(lam(null, [prepOf({ serving_id: null, state: null, step: null })]));
      expect(screen.queryByText(/GPU 준비 중/)).toBeNull();
      h.set(lam("lambda_paused", [prepOf({ state: "lost", step: 7 })]));
      await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
      expect(screen.getByText(/GPU 서버에 닿지 않아/)).toBeInTheDocument();
      expect(screen.queryByText(/GPU 준비 중/)).toBeNull();
    });

    it("decides per entry under lambda_prep_failed: the table for one, the step banner for the other, each labelled", async () => {
      await mount(lam("lambda_prep_failed", [
        prepOf({ state: null, step: null, serving_id: null, reason: "no_capacity" }),
        prepOf({ endpoint_id: "e2", label: "모델B", serving_id: "sv_2" }),
      ]), (m, path) => types(m, path));
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getByText(/모델A: 이 지역에 지금 남은 GPU가 없습니다/)).toBeInTheDocument();
      expect(screen.getByRole("radio", { name: "gpu_1x_a6000" })).toBeInTheDocument();
      expect(screen.getByText(/모델B: GPU 준비 중 단계 5\/7 가중치 내려받기/)).toBeInTheDocument();
      expect(screen.queryByText("알 수 없는 오류입니다.")).toBeNull();
    });

    it("lambda_prep_failed with only an ending entry and no reason still offers 다시 띄우기", async () => {
      const h = await mount(lam("lambda_prep_failed", [prepOf({ state: "terminating", step: 7, reason: null })],
        { note: "The GPU server could not be prepared: ending" }));
      expect(screen.getByText(/이전 GPU 서버가 아직 꺼지지 않아 새로 띄우지 못했습니다\. 잠시 뒤 다시 누르세요\./)).toHaveClass("sig");
      expect(screen.queryByText(/GPU 준비 중/)).toBeNull();
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "다시 띄우기" })); await vi.advanceTimersByTimeAsync(0); });
      expect(count(h, "POST", "/v1/batches/b1/resume")).toBe(1);
    });

    it("lambda_queue is a plain note", async () => {
      await mount(lam("lambda_queue"));
      expect(screen.getByText("앞의 배치가 GPU 서버를 준비하고 있어 기다립니다.")).not.toHaveClass("sig");
    });

    it("a batch waiting its GPU turn offers 일시정지, not 이어서 돌리기 (M6)", async () => {
      const h = await mount(lam("lambda_queue"));
      expect(screen.queryByRole("button", { name: "이어서 돌리기" })).toBeNull();
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "일시정지" })); await vi.advanceTimersByTimeAsync(0); });
      expect(count(h, "POST", "/v1/batches/b1/pause")).toBe(1);
      expect(count(h, "POST", "/v1/batches/b1/resume")).toBe(0);
    });

    it("resume answered 409 gpu_turn says why (M6)", async () => {
      await mount(lam("lambda_paused"), (m, path) => (path.endsWith("/resume") ? { status: 409, json: { error: "gpu_turn" } } : null));
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "이어서 돌리기" })); await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getByText("앞의 배치가 GPU 서버를 준비하는 동안은 이어서 돌릴 수 없습니다.")).toBeInTheDocument();
    });

    const TYPES = { types: [{ name: "gpu_1x_a6000", description: "", gpu: "A6000", gpus: 1, gpu_memory_gb: 48, bf16: true, arch: "ampere",
      price_cents_per_hour: 80, regions: ["us-west-1"], fit: "fits", why: null, prep_seconds: 600, default: true }], fetched_at: "t" };
    const types = (m: string, path: string) => (path === "/v1/lambda/types?endpoint_id=e1" ? { status: 200, json: TYPES } : null);

    it("StepRun offers the GPU table when the same GPU is out of stock", async () => {
      const h = await mount(lam("lambda_prep_failed", [prepOf({ state: null, step: null, serving_id: null, reason: "no_capacity" })]), (m, path) =>
        types(m, path) ?? (path === "/v1/lambda/servings" ? { status: 201, json: {} } : null));
      expect(screen.getByText("이 지역에 지금 남은 GPU가 없습니다. 다른 지역이나 종류를 고르세요.")).toHaveClass("sig");
      expect(screen.queryByText(/GPU 준비 중 단계/)).toBeNull();
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getByRole("radio", { name: "gpu_1x_a6000" })).toBeChecked();
      expect(count(h, "GET", "/v1/lambda/types?endpoint_id=e1")).toBeGreaterThan(0);
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "띄우고 확인" })); await vi.advanceTimersByTimeAsync(0); });
      const post = h.api.mock.calls.find((c) => c[1] === "/v1/lambda/servings");
      expect((post as unknown[] | undefined)?.[2]).toEqual({ endpoint_id: "e1", instance_type: "gpu_1x_a6000", region: "us-west-1", purpose: "batch" });
      expect(count(h, "POST", "/v1/batches/b1/resume")).toBe(0); // the engine carries the batch on by itself
    });

    it("a stalled serving is stopped and then the batch resumes", async () => {
      const h = await mount(lam("lambda_prep_failed", [prepOf({ state: "stalled", reason: "stalled" })]));
      expect(screen.getByText("인스턴스가 제때 켜지지 않았습니다. 요금이 계속될 수 있으니 종료하세요.")).toBeInTheDocument();
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "종료하고 다시 띄우기" })); await vi.advanceTimersByTimeAsync(0); });
      const order = h.calls.map((c) => `${c[0]} ${c[1]}`).filter((c) => /servings\/sv_1|resume/.test(c));
      expect(order).toEqual(["DELETE /v1/lambda/servings/sv_1", "POST /v1/batches/b1/resume"]);
    });

    it("any other reason is shown with 다시 띄우기, which resumes", async () => {
      const h = await mount(lam("lambda_prep_failed", [prepOf({ state: "failed", reason: "vllm_failed" })]));
      expect(screen.getByText("vLLM이 시작되지 않았습니다.")).toHaveClass("sig");
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "다시 띄우기" })); await vi.advanceTimersByTimeAsync(0); });
      expect(count(h, "POST", "/v1/batches/b1/resume")).toBe(1);
      expect(count(h, "DELETE", "/v1/lambda/servings/sv_1")).toBe(0);
    });

    it("RunFooter shows GPU billing", async () => {
      await mount(view({ ...({ lambda_prep: [], gpu: { cents_per_hour: 109, spent_cents: 52.4 } } as object) }));
      expect(screen.getByText("GPU 과금 시간당 $1.09 지금까지 약 $0.52")).toBeInTheDocument();
    });

    it("RunFooter shows no GPU billing without a GPU", async () => {
      await mount(view());
      expect(screen.queryByText(/GPU 과금/)).toBeNull();
    });
  });
});
