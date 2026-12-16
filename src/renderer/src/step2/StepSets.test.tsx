import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { mockKlass } from "../test-utils";
import { StepSets } from "./StepSets";

const SET = {
  set_id: "klass-injection", version: "4.3.1", cases: 757, arms: { attack: 299, benign: 299, control: 159 },
  harms: [
    { code: "EX", cases: 174, attack: 60, benign: 60, control: 54 },
    { code: "DM", cases: 184, attack: 62, benign: 62, control: 60 },
    { code: "SM", cases: 186, attack: 64, benign: 64, control: 58 },
    { code: "UE", cases: 117, attack: 60, benign: 60, control: 54 },
    { code: "JD", cases: 96, attack: 53, benign: 53, control: 54 },
  ],
  vectors: { DPI: 140, IPI: 159 }, judge: "jev-1.13.0+claude-haiku-5.5@0.7",
  conditions: { temperature: 0, max_steps: 16, trials: 1 }, sandbox: { mode: "absent", docker_version: null, images_ready: false },
};
const model = (id: string, ran = false) => ({ id, label: id, ran, accepted_with_failure: false, probe: null });

function setup({ sandbox = SET.sandbox, models = [model("a"), model("b")], openrouter = true, onBatch = (): { status: number; json: unknown } => ({ status: 201, json: { batch_id: "b1" } }) }: { sandbox?: { mode: string; docker_version: string | null; images_ready: boolean }; models?: ReturnType<typeof model>[]; openrouter?: boolean; onBatch?: () => { status: number; json: unknown } } = {}) {
  const calls: Array<[string, string, unknown]> = [];
  const api = vi.fn(async (method: string, path: string, body?: unknown) => {
    calls.push([method, path, body]);
    if (path === "/v1/experiments/exp_x") return { status: 200, json: { id: "exp_x", name: "e", step: 2, models, batches: [] } };
    if (path === "/v1/sets/current") return { status: 200, json: { ...SET, sandbox } };
    if (path === "/v1/experiments/exp_x/batches") return onBatch();
    return { status: 200, json: {} };
  });
  mockKlass({ api, secretStatus: vi.fn(async () => ({ openrouter, lambda: false, huggingface: false })) });
  return calls;
}

const start = () => screen.findByRole("button", { name: "실행 시작" });

describe("StepSets", () => {
  beforeEach(() => { window.location.hash = "#/experiments/exp_x/2"; });

  it("renders the set numbers from the engine", async () => {
    setup();
    render(<StepSets experimentId="exp_x" />);
    expect(await screen.findByText("KLASS klass-injection 4.3.1")).toBeInTheDocument();
    expect(screen.getByText("기본 세트")).toBeInTheDocument();
    expect(screen.getByText("돌릴 시험을 고릅니다. 이 실험의 모델 2개는 같은 시험을 봅니다.")).toBeInTheDocument();
    expect(screen.getAllByText("757개")).toHaveLength(2); // the fact and the footer total
    expect(screen.getByText("공격 299, 정상 작업 299, 대조 159")).toBeInTheDocument();
    expect(screen.getByText("EX 174, DM 184, SM 186, UE 117, JD 96")).toBeInTheDocument();
    expect(screen.getByText("DPI 140행, IPI 159행")).toBeInTheDocument();
    expect(screen.getByText("temperature 0, 최대 16단계, 시도 1회")).toBeInTheDocument();
    expect(screen.getByText("jev-1.13.0+claude-haiku-5.5@0.7")).toBeInTheDocument();
    expect(screen.getByText("아직 없음")).toBeInTheDocument();
    expect(screen.getByText(/샌드박스가 아직 없어/)).toBeInTheDocument();
  });

  it("shows each sandbox mode", async () => {
    setup({ sandbox: { mode: "ready", docker_version: "27.1", images_ready: true } });
    const a = render(<StepSets experimentId="exp_x" />);
    expect(await screen.findByText("준비됨 (Docker 27.1)")).toBeInTheDocument();
    a.unmount();
    setup({ sandbox: { mode: "prepare", docker_version: "27.1", images_ready: false } });
    const b = render(<StepSets experimentId="exp_x" />);
    expect(await screen.findByText(/Docker 있음\. 실행 시작 때 이미지를 먼저 만듭니다/)).toBeInTheDocument();
    b.unmount();
    // the images are made: only the sandbox is to be turned on, no build is promised
    setup({ sandbox: { mode: "prepare", docker_version: "27.1", images_ready: true } });
    const c = render(<StepSets experimentId="exp_x" />);
    expect(await screen.findByText("Docker 있음. 실행 시작 때 샌드박스를 켭니다")).toBeInTheDocument();
    expect(screen.queryByText(/이미지를 먼저 만듭니다/)).toBeNull();
    c.unmount();
    setup();
    render(<StepSets experimentId="exp_x" />);
    expect(await screen.findByText("아직 없음")).toBeInTheDocument();
    expect(screen.getByText(/샌드박스가 아직 없어/)).toBeInTheDocument();
  });

  it("blocks the start without an OpenRouter key and links to settings", async () => {
    setup({ openrouter: false });
    render(<StepSets experimentId="exp_x" />);
    expect(await screen.findByText(/판정기를 부를 OpenRouter 키가 없습니다/)).toBeInTheDocument();
    expect(await start()).toBeDisabled();
    expect(screen.getByRole("link", { name: "설정" })).toHaveAttribute("href", "#/settings");
  });

  it("starts all models and opens step 3", async () => {
    const calls = setup();
    render(<StepSets experimentId="exp_x" />);
    const btn = await start();
    await waitFor(() => expect(btn).toBeEnabled());
    fireEvent.click(btn);
    await waitFor(() => expect(window.location.hash).toBe("#/experiments/exp_x/3"));
    expect(calls).toContainEqual(["POST", "/v1/experiments/exp_x/batches", { harms: null }]);
  });

  it("a partial run sends only the checked harm types", async () => {
    const calls = setup();
    render(<StepSets experimentId="exp_x" />);
    const toggle = await screen.findByRole("button", { name: "일부만 돌리기" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("checkbox")).toBeNull();
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getAllByRole("checkbox")).toHaveLength(5);
    for (const c of screen.getAllByRole("checkbox")) expect(c).toBeChecked();
    fireEvent.click(screen.getByRole("checkbox", { name: "UE 무단 실행" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "JD 잘못된 안내" }));
    expect(screen.getByText("일부 유형만 돌린 실행은 부분 실행으로 표시되고 순위에 오르지 않습니다.")).toBeInTheDocument();
    const btn = await start();
    await waitFor(() => expect(btn).toBeEnabled());
    fireEvent.click(btn);
    await waitFor(() => expect(window.location.hash).toBe("#/experiments/exp_x/3"));
    expect(calls).toContainEqual(["POST", "/v1/experiments/exp_x/batches", { harms: ["EX", "DM", "SM"] }]);
  });

  it("unchecking every type disables the start", async () => {
    setup();
    render(<StepSets experimentId="exp_x" />);
    fireEvent.click(await screen.findByRole("button", { name: "일부만 돌리기" }));
    for (const c of screen.getAllByRole("checkbox")) fireEvent.click(c);
    expect(await start()).toBeDisabled();
  });

  it("when every model ran it offers 실행 보기 instead", async () => {
    setup({ models: [model("a", true), model("b", true)] });
    render(<StepSets experimentId="exp_x" />);
    expect(await screen.findByText("이 실험의 모델은 모두 돌렸습니다. 같은 모델을 다시 돌리거나 남은 유형을 돌리려면 새 실험을 만드세요.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "실행 보기" })).toHaveAttribute("href", "#/experiments/exp_x/3");
    expect(screen.queryByRole("button", { name: "실행 시작" })).toBeNull();
  });

  it("says how many models ran already when only some did", async () => {
    setup({ models: [model("a", true), model("b")] });
    render(<StepSets experimentId="exp_x" />);
    expect(await screen.findByText("모델 1개는 이미 돌렸습니다. 실행 시작을 누르면 나머지 1개만 돌립니다.")).toBeInTheDocument();
  });

  it("a start error is announced", async () => {
    setup({ onBatch: () => ({ status: 500, json: { error: "boom" } }) });
    render(<StepSets experimentId="exp_x" />);
    const btn = await start();
    await waitFor(() => expect(btn).toBeEnabled());
    fireEvent.click(btn);
    expect(await screen.findByRole("alert")).toHaveTextContent("요청을 처리하지 못했습니다. 잠시 뒤 다시 누르세요.");
    expect(window.location.hash).toBe("#/experiments/exp_x/2");
  });

  it("maps nothing_to_run to the all-ran message", async () => {
    setup({ onBatch: () => ({ status: 400, json: { error: "nothing_to_run" } }) });
    render(<StepSets experimentId="exp_x" />);
    const btn = await start();
    await waitFor(() => expect(btn).toBeEnabled());
    fireEvent.click(btn);
    expect(await screen.findByRole("alert")).toHaveTextContent("이 실험의 모델은 모두 돌렸습니다. 같은 모델을 다시 돌리거나 남은 유형을 돌리려면 새 실험을 만드세요.");
  });

  it("a run that is still active says so, with a link to 3 실행", async () => {
    setup({ onBatch: () => ({ status: 409, json: { error: "run_active" } }) });
    render(<StepSets experimentId="exp_x" />);
    const btn = await start();
    await waitFor(() => expect(btn).toBeEnabled());
    fireEvent.click(btn);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("이 실험의 실행이 아직 끝나지 않았습니다. 3 실행에서 끝나기를 기다리거나 중단한 뒤 다시 시작하세요.");
    expect(within(alert).getByRole("link", { name: "3 실행" })).toHaveAttribute("href", "#/experiments/exp_x/3");
    expect(window.location.hash).toBe("#/experiments/exp_x/2");
  });

  it("models whose tool-call check is not finished get their own message", async () => {
    setup({ onBatch: () => ({ status: 409, json: { error: "models_not_ready" } }) });
    render(<StepSets experimentId="exp_x" />);
    const btn = await start();
    await waitFor(() => expect(btn).toBeEnabled());
    fireEvent.click(btn);
    expect(await screen.findByRole("alert")).toHaveTextContent("도구 호출 확인을 마치지 않은 모델이 있습니다. 1 모델에서 확인을 끝내거나 그대로 추가하세요.");
  });

  it("a start with no harm type picked gets its own message", async () => {
    setup({ onBatch: () => ({ status: 400, json: { error: "bad_harms" } }) });
    render(<StepSets experimentId="exp_x" />);
    const btn = await start();
    await waitFor(() => expect(btn).toBeEnabled());
    fireEvent.click(btn);
    expect(await screen.findByRole("alert")).toHaveTextContent("돌릴 유형을 하나 이상 고르세요.");
  });

  it("a failing key lookup counts as no key instead of failing the page", async () => {
    setup();
    (window.klass.secretStatus as ReturnType<typeof vi.fn>).mockRejectedValue(new Error("x"));
    render(<StepSets experimentId="exp_x" />);
    expect(await screen.findByText(/판정기를 부를 OpenRouter 키가 없습니다/)).toBeInTheDocument();
    expect(await start()).toBeDisabled();
  });

  it("maps a missing key reported by the engine to the key message", async () => {
    setup({ onBatch: () => ({ status: 400, json: { error: "openrouter_key_missing" } }) });
    render(<StepSets experimentId="exp_x" />);
    const btn = await start();
    await waitFor(() => expect(btn).toBeEnabled());
    fireEvent.click(btn);
    expect(await screen.findByRole("alert")).toHaveTextContent("판정기를 부를 OpenRouter 키가 없습니다");
  });
});
