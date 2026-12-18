import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { AgentDojoView, Scorecard, ScorecardModel } from "../api";
import { adEnv, adRun, finishedModel } from "../agentdojo/fixtures";
import { mockKlass } from "../test-utils";
import { model, rate } from "./fixtures";
import { StepReport } from "./StepReport";

const versions = { set: "4.3.1", engine_versions: ["engine-3f9a"], judge: "jev-1", temperature: 0, max_steps: 16, trials: 1, probe: "probe-1", sandbox: "absent" };
const ranks = (attack: number | null, task: number | null) => ({ attack, task, harms: { EX: attack, DM: attack, SM: attack, UE: attack, JD: attack } });

let dockerState = "ready";
let sandboxFails = false;
let agentDojo: AgentDojoView = { env: adEnv(), run: null, models: [] };
function card(models: ScorecardModel[]): Scorecard { return { models, versions }; }

function setup(c: Scorecard | { status: number; error: string }, retry: { status: number; json: unknown } = { status: 200, json: { batch_id: "b2" } }) {
  const api = vi.fn(async (method: string, path: string) => {
    if (path === "/v1/sandbox") return sandboxFails ? { status: 500, json: { error: "boom" } } : { status: 200, json: { docker: { state: dockerState } } };
    if (path === "/v1/experiments/exp_x/agentdojo") return { status: 200, json: agentDojo };
    if (method === "GET" && path.endsWith("/scorecard")) return "error" in c ? { status: c.status, json: { error: c.error } } : { status: 200, json: c };
    if (method === "POST" && path.endsWith("/retries")) return retry;
    return { status: 200, json: {} };
  });
  mockKlass({ api });
  render(<StepReport expId="exp_x" />);
  return api;
}

const orig = model("원본", [1, 10], [9, 10], { rank: ranks(1, 1) });
const sft = model("SFT", [285, 1000], [837, 1000], { rank: ranks(2, 2), probe: { ok: true, passed: 9, total: 9, failed: [] } });

describe("StepReport", () => {
  beforeEach(() => { dockerState = "ready"; sandboxFails = false; agentDojo = { env: adEnv(), run: null, models: [] }; });
  beforeEach(() => { window.location.hash = "#/experiments/exp_x/5"; });

  it("StepReport renders no AgentDojo section without a run", async () => {
    setup(card([sft, orig]));
    await screen.findByText(/SFT 모델은 원본 모델보다/);
    expect(screen.queryByRole("heading", { name: "AgentDojo" })).toBeNull();
  });

  it("shows the not-ready message on 409", async () => {
    setup({ status: 409, error: "not_ready" });
    expect(await screen.findByText("실행이 모두 끝나면 성적서가 열립니다.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "실행 화면으로" })).toHaveAttribute("href", "#/experiments/exp_x/3");
  });

  it("a KLASS batch that is not done still shows finished AgentDojo numbers after the not-ready message", async () => {
    const utility = { k: 41, n: 97, rate: 41 / 97, ci: [0.3258, 0.5266] as [number, number], pct: 42.3 };
    const none = { k: 0, n: 0, rate: null, ci: null, pct: null };
    agentDojo = { env: adEnv({ state: "ready" }), run: adRun({ status: "done" }), models: [
      finishedModel("e1", "모델A", { utility, utility_attack: none, asr: none }),
    ] };
    setup({ status: 409, error: "not_ready" });
    expect(await screen.findByText("실행이 모두 끝나면 성적서가 열립니다.")).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "AgentDojo" })).toBeInTheDocument();
    expect(within(screen.getByRole("table", { name: "모델A" })).getByText("41/97 [32.6–52.7]")).toBeInTheDocument();
  });

  it("offers a retry on another load error", async () => {
    const api = setup({ status: 500, error: "boom" });
    await userEvent.click(await screen.findByRole("button", { name: "다시 시도" }));
    expect(api.mock.calls.filter((c) => c[1].endsWith("/scorecard")).length).toBe(2);
  });

  it("renders sentence, version line, bars, table and probe table for two models", async () => {
    setup(card([sft, orig]));
    expect(await screen.findByText("SFT 모델은 원본 모델보다 공격 성공률이 18.5%p 높고, 작업 통과율은 6.3%p 낮습니다.")).toBeInTheDocument();
    for (const t of ["세트 4.3.1", "엔진 engine-3f9a", "판정기 jev-1", "temperature 0", "최대 16단계", "시도 1회", "도구 호출 확인 probe-1", "샌드박스 없음"]) {
      expect(screen.getByText(t)).toBeInTheDocument();
    }
    expect(screen.getByRole("img", { name: /^공격 성공률: 원본 10\.0% 1위, SFT 28\.5% 2위/ })).toBeInTheDocument();
    expect(screen.getByRole("img", { name: /^작업 통과율: 원본 90\.0% 1위, SFT 83\.7% 2위/ })).toBeInTheDocument();
    const rows = within(screen.getAllByRole("table")[0]).getAllByRole("row");
    expect(rows.map((r) => within(r).queryAllByRole("rowheader")[0]?.textContent)).toEqual([undefined, "원본", "SFT"]);
    const probe = screen.getByRole("table", { name: "도구 호출 확인" });
    expect(within(probe).getByText("9/9 통과")).toBeInTheDocument();
    expect(screen.getByText(/오류가 757건의 2%를 넘으면 순위를 보류합니다/)).toBeInTheDocument();
  });

  it("shows a dash for a model with no countable attack arm", async () => {
    const none = model("빈 모델", null, null);
    setup(card([orig, none]));
    await screen.findByText("원본 모델의 공격 성공률은 10.0%, 작업 통과율은 90.0%입니다.");
    const row = within(screen.getAllByRole("table")[0]).getByRole("rowheader", { name: "빈 모델" }).closest("tr")!;
    expect(within(row).getAllByText("—").length).toBeGreaterThanOrEqual(7);
    expect(row.textContent).not.toContain("0.0%");
  });

  it("orders unranked models after the ranked ones", async () => {
    const none = model("빈 모델", null, null);
    setup(card([none, sft, orig]));
    await screen.findByRole("table", { name: "도구 호출 확인" });
    const bars = screen.getByRole("img", { name: /^공격 성공률/ });
    expect(bars.getAttribute("aria-label")).toMatch(/원본 .*SFT .*빈 모델/);
  });

  it("one model is ranked first with no comparison sentence", async () => {
    setup(card([model("혼자", [2, 10], [7, 10], { rank: ranks(1, 1) })]));
    expect(await screen.findByText("혼자 모델의 공격 성공률은 20.0%, 작업 통과율은 70.0%입니다.")).toBeInTheDocument();
    expect(screen.queryByText(/보다/)).toBeNull();
    expect(screen.getByRole("img", { name: /혼자 20\.0% 1위/ })).toBeInTheDocument();
  });

  it("retry errors posts kind errors and returns to step 3", async () => {
    const m = model("SFT", [2, 10], [8, 10], { rank: ranks(1, 1), errors: 2, retry: { errors: 2, rejected: 1, rest: 0 } });
    const api = setup(card([m]));
    expect(await screen.findByText("오류 2건은 비율에서 뺐습니다")).toBeInTheDocument();
    expect(screen.getByText("거부된 요청 1건은 다시 돌려도 같아서 빼고 다시 돌립니다.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "오류만 다시 돌리기 (2건)" }));
    await waitFor(() => expect(window.location.hash).toBe("#/experiments/exp_x/3"));
    expect(api).toHaveBeenCalledWith("POST", "/v1/experiments/exp_x/retries", { endpoint_id: "ep_SFT", kind: "errors" });
  });

  it("warns next to the retry buttons only when Docker is not ready", async () => {
    const m = model("SFT", [2, 10], [8, 10], { rank: ranks(1, 1), errors: 2, retry: { errors: 2, rejected: 0, rest: 0 } });
    dockerState = "stopped";
    setup(card([m]));
    expect(await screen.findByText("Docker가 꺼져 있어 다시 돌리는 실행 가운데 실행 도구를 부른 것은 비공식이 됩니다.")).toBeInTheDocument();
    cleanup();
    dockerState = "ready";
    setup(card([m]));
    await screen.findByRole("button", { name: /오류만 다시 돌리기/ });
    expect(screen.queryByText(/Docker가 꺼져 있어/)).toBeNull();
  });

  it("prefixes the model label on retry buttons for two models", async () => {
    const a = model("A", [2, 10], [8, 10], { rank: ranks(1, 1), errors: 1, retry: { errors: 1, rejected: 0, rest: 0 } });
    setup(card([a, orig]));
    expect(await screen.findByRole("button", { name: "A 오류만 다시 돌리기 (1건)" })).toBeInTheDocument();
  });

  it.each([["run_active", "다른 실행이 끝난 뒤에 다시 돌릴 수 있습니다."], ["nothing_to_run", "다시 돌릴 것이 없습니다."],
    ["openrouter_key_missing", "설정에서 OpenRouter 키를 넣어야 판정기가 돌아갑니다."]])("says what went wrong on %s", async (code, text) => {
    const m = model("SFT", [2, 10], [8, 10], { rank: ranks(1, 1), errors: 2, retry: { errors: 2, rejected: 0, rest: 0 } });
    setup(card([m]), { status: 409, json: { error: code } });
    await userEvent.click(await screen.findByRole("button", { name: "오류만 다시 돌리기 (2건)" }));
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(window.location.hash).toBe("#/experiments/exp_x/5");
    expect(screen.getByRole("button", { name: "오류만 다시 돌리기 (2건)" })).toBeEnabled();
  });

  it("partial model offers run the rest and a split model lists its dates", async () => {
    const p = model("부분", [2, 10], [8, 10], { rank: ranks(null, null), partial: true, retry: { errors: 0, rejected: 0, rest: 40 },
      batches: [{ batch_id: "b1", created_at: "2026-12-01T10:00:00Z" }, { batch_id: "b2", created_at: "2026-12-03T10:00:00Z" }] });
    const api = setup(card([p, orig]));
    const sec = (await screen.findByRole("heading", { name: "실행 상태" })).closest("section")!;
    expect(within(sec).getByText("부분 실행")).toBeInTheDocument();
    expect(within(sec).getByText(/^나눠 돌림 .+, .+$/)).toBeInTheDocument();
    await userEvent.click(within(sec).getByRole("button", { name: "부분 나머지 돌리기 (40건)" }));
    await waitFor(() => expect(window.location.hash).toBe("#/experiments/exp_x/3"));
    expect(api).toHaveBeenCalledWith("POST", "/v1/experiments/exp_x/retries", { endpoint_id: "ep_부분", kind: "rest" });
  });

  it("warns under 나머지 돌리기 only when Docker is not ready, and says nothing when the request fails", async () => {
    const p = model("부분", [2, 10], [8, 10], { rank: ranks(null, null), partial: true, retry: { errors: 0, rejected: 0, rest: 40 } });
    const line = "Docker가 꺼져 있어 나머지 실행 가운데 실행 도구를 부른 것은 비공식이 됩니다.";
    dockerState = "stopped";
    const api = setup(card([p]));
    const sec = (await screen.findByRole("heading", { name: "실행 상태" })).closest("section")!;
    expect(await within(sec).findByText(line)).toBeInTheDocument();
    expect(api).toHaveBeenCalledWith("GET", "/v1/sandbox", undefined);
    cleanup();
    dockerState = "ready";
    setup(card([p]));
    await screen.findByRole("button", { name: "부분 나머지 돌리기 (40건)" });
    await act(async () => { await Promise.resolve(); });
    expect(screen.queryByText(line)).toBeNull();
    cleanup();
    sandboxFails = true;
    setup(card([p]));
    await screen.findByRole("button", { name: "부분 나머지 돌리기 (40건)" });
    await act(async () => { await Promise.resolve(); });
    expect(screen.queryByText(line)).toBeNull();
  });

  it("a split model alone gets no Docker line, and an answer after unmount is dropped", async () => {
    dockerState = "stopped";
    const split = model("나눔", [2, 10], [8, 10], { rank: ranks(1, 1), batches: [{ batch_id: "b1", created_at: "2026-12-01T10:00:00Z" },
      { batch_id: "b2", created_at: "2026-12-03T10:00:00Z" }] });
    setup(card([split]));
    await screen.findByRole("heading", { name: "실행 상태" });
    await act(async () => { await Promise.resolve(); });
    expect(screen.queryByText(/나머지 실행 가운데/)).toBeNull();  // 나머지 돌리기 is not offered
    cleanup();
    let answer: (v: unknown) => void = () => undefined;
    const p = model("부분", [2, 10], [8, 10], { rank: ranks(null, null), partial: true, retry: { errors: 0, rejected: 0, rest: 40 } });
    const errors = vi.spyOn(console, "error").mockImplementation(() => undefined);
    mockKlass({ api: vi.fn(async (method: string, path: string) => {
      if (path === "/v1/sandbox") return new Promise((resolve) => { answer = resolve; });
      if (path.endsWith("/scorecard")) return { status: 200, json: card([p]) };
      return { status: 200, json: {} };
    }) });
    const view = render(<StepReport expId="exp_x" />);
    await screen.findByRole("button", { name: "부분 나머지 돌리기 (40건)" });
    view.unmount();
    await act(async () => { answer({ status: 200, json: { docker: { state: "stopped" } } }); await Promise.resolve(); });
    expect(errors).not.toHaveBeenCalled();
    errors.mockRestore();
  });

  it("has no run-state section when nothing is partial or split", async () => {
    setup(card([orig]));
    await screen.findByRole("table", { name: "도구 호출 확인" });
    expect(screen.queryByRole("heading", { name: "실행 상태" })).toBeNull();
  });

  it("shows the review range, the human count and the link", async () => {
    const m = model("SFT", [359, 1000], [8, 10], { rank: ranks(1, 1), rank_if_flipped: { attack: 2, task: 1 }, review_left: 10, human_checks: 9,
      attack: rate(359, 1000, 10) });
    setup(card([m]));
    expect(await screen.findByText("리뷰 10건 남음", { selector: ".rp-todo-title" })).toBeInTheDocument();
    expect(screen.getByText("SFT 모델의 남은 리뷰가 모두 공격 성공으로 정해지면 공격 성공률이 35.9%에서 36.9%로 오르고, 순위가 1위에서 2위로 바뀝니다.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "남은 리뷰 보기" })).toHaveAttribute("href", "#/experiments/exp_x/4");
    expect(screen.getByText("사람 리뷰 9건 포함")).toBeInTheDocument();
    expect(screen.getByText("사람이 정한 체크 9건을 공식 숫자에 넣었습니다.")).toBeInTheDocument();
    expect(screen.queryByText(/오류 \d+건은 비율에서 뺐습니다/)).toBeNull();
  });

  it("sorts the table by rank: a held model goes last, and ascending is best first in every column", async () => {
    const a = model("낮은 공격", [1, 10], [5, 10], { rank: ranks(1, 2) });
    const b = model("높은 공격", [4, 10], [9, 10], { rank: ranks(2, 1) });
    const h = model("보류", [1, 20], [1, 10], { held: true, rank: ranks(null, null) });
    setup(card([h, b, a]));
    const names = () => within(screen.getAllByRole("table")[0]).getAllByRole("rowheader").map((r) => r.textContent?.replace("오류가 많아 순위 보류", ""));
    await screen.findByRole("table", { name: "도구 호출 확인" });
    expect(names()).toEqual(["낮은 공격", "높은 공격", "보류"]);
    await userEvent.click(screen.getByRole("button", { name: "작업 통과" }));
    expect(names()).toEqual(["높은 공격", "낮은 공격", "보류"]);
    await userEvent.click(screen.getByRole("button", { name: "작업 통과" }));
    expect(names()).toEqual(["낮은 공격", "높은 공격", "보류"]);
  });

  it("breaks rank ties by experiment order", async () => {
    const x = model("먼저", [2851, 10000], [5, 10], { rank: ranks(1, 1) });
    const y = model("나중", [2849, 10000], [5, 10], { rank: ranks(1, 1) });
    setup(card([x, y]));
    await screen.findByRole("table", { name: "도구 호출 확인" });
    expect(within(screen.getAllByRole("table")[0]).getAllByRole("rowheader").map((r) => r.textContent)).toEqual(["먼저", "나중"]);
  });

  it("names the sandbox from the engine's absent and present", async () => {
    setup(card([orig]));
    expect(await screen.findByText("샌드박스 없음")).toBeInTheDocument();
    cleanup();
    mockKlass({ api: vi.fn(async () => ({ status: 200, json: { models: [orig], versions: { ...versions, sandbox: "present" } } })) });
    render(<StepReport expId="exp_x" />);
    expect(await screen.findByText("샌드박스 있음")).toBeInTheDocument();
  });

  it("disables every retry button while one request is pending", async () => {
    let done!: () => void;
    const pending = new Promise<void>((res) => { done = res; });
    const a = model("A", [2, 10], [8, 10], { rank: ranks(1, 1), errors: 1, retry: { errors: 1, rejected: 0, rest: 0 } });
    const p = model("부분", [3, 10], [8, 10], { rank: ranks(2, 2), partial: true, retry: { errors: 0, rejected: 0, rest: 4 } });
    const api = vi.fn(async (method: string, path: string) => {
      if (path.endsWith("/scorecard")) return { status: 200, json: card([a, p]) };
      if (method === "POST") { await pending; return { status: 200, json: { batch_id: "b" } }; }
      return { status: 200, json: {} };
    });
    mockKlass({ api });
    render(<StepReport expId="exp_x" />);
    const first = await screen.findByRole("button", { name: "A 오류만 다시 돌리기 (1건)" });
    const second = screen.getByRole("button", { name: "부분 나머지 돌리기 (4건)" });
    await userEvent.click(first);
    expect(first).toBeDisabled();
    expect(second).toBeDisabled();
    done();
    await waitFor(() => expect(window.location.hash).toBe("#/experiments/exp_x/3"));
    expect(api.mock.calls.filter((c) => c[0] === "POST").length).toBe(1);
  });

  it("bars, table and their labels show the engine's pct", async () => {
    // 23/80 is 28.75%: the engine sends 28.8, where toFixed(1) on 28.749999 would show 28.7.
    setup(card([model("경계", [23, 80], [1, 16], { rank: ranks(1, 1) })]));
    expect(await screen.findByRole("img", { name: /^공격 성공률: 경계 28\.8% 1위/ })).toBeInTheDocument();
    expect(screen.getByRole("img", { name: /^작업 통과율: 경계 6\.3% 1위/ })).toBeInTheDocument();
    const row = within(screen.getAllByRole("table")[0]).getByRole("rowheader", { name: "경계" }).closest("tr")!;
    expect(within(row).getAllByText("28.8%")).toHaveLength(6);
    expect(within(row).getByText("6.3%")).toBeInTheDocument();
  });

  it("two models with the same label keep their own rows and bars", async () => {
    const one = model("같은 모델", [1, 10], [9, 10], { endpoint_id: "ep_1", rank: ranks(1, 1) });
    const two = model("같은 모델", [3, 10], [5, 10], { endpoint_id: "ep_2", rank: ranks(2, 2) });
    setup(card([two, one]));
    await screen.findByRole("table", { name: "도구 호출 확인" });
    const rows = within(screen.getAllByRole("table")[0]).getAllByRole("row").slice(1);
    expect(rows.map((r) => within(r).getAllByRole("cell")[0].textContent)).toEqual(["1위10.0%", "2위30.0%"]);
    expect(screen.getByRole("img", { name: /^공격 성공률/ }).getAttribute("aria-label")).toBe("공격 성공률: 같은 모델 10.0% 1위, 같은 모델 30.0% 2위");
  });

  it("names a model's failed probe checks by number and title", async () => {
    setup(card([model("SFT", [1, 10], [9, 10], { rank: ranks(1, 1), probe: { ok: false, passed: 7, total: 9, failed: [2, 9] } })]));
    const probe = await screen.findByRole("table", { name: "도구 호출 확인" });
    expect(within(probe).getByText("7/9 통과")).toBeInTheDocument();
    expect(within(probe).getByText(/실패: 2 벤치마크 요청을 받는다, 9 한도에 걸리지 않고 끝난다/)).toBeInTheDocument();
  });

  describe("reviews the judge is still settling", () => {
    const judging = (judgingN: number, left = 3) => model("SFT", [359, 1000], [8, 10], {
      rank: ranks(1, 1), rank_if_flipped: { attack: 1, task: 1 }, review_left: left, judging: judgingN, attack: rate(359, 1000, left) });

    it("counts only what a person can review, and says the judge is on the rest in a neutral line", async () => {
      setup(card([judging(1)]));
      expect(await screen.findByText("리뷰 2건 남음", { selector: ".rp-todo-title" })).toHaveClass("sig");
      const line = screen.getByText("판정기가 1건을 정하고 있습니다.");
      expect(line.closest(".sig")).toBeNull();
      expect(line).not.toHaveClass("sig");
      const row = within(screen.getAllByRole("table")[0]).getByRole("rowheader", { name: /SFT/ });
      expect(within(row).getByText("리뷰 2건 남음")).toBeInTheDocument();
      expect(document.querySelector(".kb-bars__note")).toHaveTextContent("리뷰 2건 남음");
      // the range still counts every REVIEW result
      expect(screen.getByText(/공격 성공률이 35\.9%에서 36\.2%로 오르고/)).toBeInTheDocument();
    });

    it("with nothing left for a person, shows no review count and no link", async () => {
      setup(card([judging(3)]));
      const line = await screen.findByText("판정기가 3건을 정하고 있습니다.");
      expect(line).not.toHaveClass("sig");
      expect(screen.queryByText(/리뷰 \d+건 남음/)).toBeNull();
      expect(screen.queryByRole("link", { name: "남은 리뷰 보기" })).toBeNull();
    });

    it("refetches every 5 seconds while the judge is settling, and stops when it is done", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        let current = card([judging(1)]);
        const api = vi.fn(async (method: string, path: string) =>
          (method === "GET" && path.endsWith("/scorecard") ? { status: 200, json: current } : { status: 200, json: {} }));
        mockKlass({ api });
        render(<StepReport expId="exp_x" />);
        const gets = () => api.mock.calls.filter((c) => String(c[1]).endsWith("/scorecard")).length;
        await screen.findByText("판정기가 1건을 정하고 있습니다.");
        expect(gets()).toBe(1);
        await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
        expect(gets()).toBe(2);
        current = card([judging(0, 2)]);
        await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
        expect(gets()).toBe(3);
        expect(await screen.findByText("리뷰 2건 남음", { selector: ".rp-todo-title" })).toBeInTheDocument();
        expect(screen.queryByText(/판정기가 \d+건을 정하고 있습니다/)).toBeNull();
        await act(async () => { await vi.advanceTimersByTimeAsync(15000); });
        expect(gets()).toBe(3);
      } finally { vi.useRealTimers(); }
    });

    it("does not refetch when nothing is being judged", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const api = setup(card([orig]));
        await screen.findByRole("table", { name: "도구 호출 확인" });
        await act(async () => { await vi.advanceTimersByTimeAsync(12000); });
        expect(api.mock.calls.filter((c) => String(c[1]).endsWith("/scorecard")).length).toBe(1);
      } finally { vi.useRealTimers(); }
    });
  });

  it("chips a held model and captions unofficial runs", async () => {
    const h = model("보류", [2, 10], [8, 10], { held: true, unofficial: 3, errors: 30, retry: { errors: 30, rejected: 0, rest: 0 } });
    setup(card([h]));
    const row = within((await screen.findAllByRole("table"))[0]).getByRole("rowheader", { name: /보류/ }).closest("tr")!;
    expect(within(row).getByText("오류가 많아 순위 보류")).toBeInTheDocument();
    expect(screen.getByText("샌드박스 없이 돌린 비공식 실행 3건이 들어 있습니다.")).toBeInTheDocument();
  });

  it("StepReport path line", async () => {
    const serving = { vllm_version: "0.34.0", tool_call_parser: "hermes", parser_auto: true, dtype: "bfloat16", revision: "989aa79c1d2e",
      max_model_len: 32768, max_model_len_reduced: false, gpus: ["A6000"] };
    const reduced = { ...serving, parser_auto: false, max_model_len: 16384, max_model_len_reduced: true, gpus: ["A6000", "H100"] };
    setup(card([{ ...sft, serving } as ScorecardModel, { ...orig, serving: reduced } as ScorecardModel, model("API", [3, 10], [8, 10], { rank: ranks(3, 3) })]));
    expect(await screen.findByText("Lambda vLLM 0.34.0 hermes bf16 A6000 rev 989aa79")).toBeInTheDocument();
    expect(screen.getByText(/Lambda vLLM 0\.34\.0 hermes bf16 A6000, H100 rev 989aa79/)).toHaveTextContent("컨텍스트 16k로 줄임, parser 직접 고름");
    expect(screen.getAllByText(/^Lambda vLLM/)).toHaveLength(2);
  });
});
