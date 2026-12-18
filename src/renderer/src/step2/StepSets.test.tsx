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
const ENV = {
  state: "none", version: "0.1.35", benchmark: "v1.2.2", step: null, steps: 3, step_name: null, packages: null,
  reason: null, detail: null, size_bytes: null, installed_at: null, python: null,
  estimate: { download_bytes: 187e6, installed_bytes: 412e6 }, counts: null,
};
const adModel = (id: string, extra: Record<string, unknown> = {}) => ({ endpoint_id: id, label: id, removed: false, excluded: null, status: "none", ...extra });
const AD = { env: ENV, run: null, models: [adModel("a"), adModel("b")] };
const model = (id: string, ran = false) => ({ id, label: id, ran, accepted_with_failure: false, probe: null });

function setup({ ad = AD, onAd = (): { status: number; json: unknown } => ({ status: 201, json: { run_id: "adr_1" } }), sandbox = SET.sandbox, models = [model("a"), model("b")], openrouter = true, onBatch = (): { status: number; json: unknown } => ({ status: 201, json: { batch_id: "b1" } }) }: { ad?: unknown; onAd?: () => { status: number; json: unknown }; sandbox?: { mode: string; docker_version: string | null; images_ready: boolean }; models?: ReturnType<typeof model>[]; openrouter?: boolean; onBatch?: () => { status: number; json: unknown } } = {}) {
  const calls: Array<[string, string, unknown]> = [];
  const api = vi.fn(async (method: string, path: string, body?: unknown) => {
    calls.push([method, path, body]);
    if (path === "/v1/experiments/exp_x") return { status: 200, json: { id: "exp_x", name: "e", step: 2, models, batches: [] } };
    if (path === "/v1/sets/current") return { status: 200, json: { ...SET, sandbox } };
    if (path === "/v1/experiments/exp_x/batches") return onBatch();
    if (path === "/v1/experiments/exp_x/agentdojo") return method === "POST" ? onAd() : { status: 200, json: ad };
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
    expect(screen.queryByRole("group", { name: "돌릴 유형" })).toBeNull();
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const harms = within(screen.getByRole("group", { name: "돌릴 유형" })).getAllByRole("checkbox");
    expect(harms).toHaveLength(5);
    for (const c of harms) expect(c).toBeChecked();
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
    for (const c of within(screen.getByRole("group", { name: "돌릴 유형" })).getAllByRole("checkbox")) fireEvent.click(c);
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

  describe("AgentDojo", () => {
    const toggle = () => screen.findByRole("checkbox", { name: "AgentDojo" });
    const footerPicked = () => screen.getByText("선택한 시험").parentElement as HTMLElement;
    const go = async () => {
      const btn = await start();
      await waitFor(() => expect(btn).toBeEnabled());
      fireEvent.click(btn);
    };

    it("leaves AgentDojo off and counts one set by default", async () => {
      setup();
      render(<StepSets experimentId="exp_x" />);
      expect(await toggle()).not.toBeChecked();
      expect(screen.getByText("외부 벤치마크")).toBeInTheDocument();
      expect(footerPicked()).toHaveTextContent("1개");
      expect(screen.queryByText("agentdojo 0.1.35")).toBeNull();
    });

    it("turning AgentDojo on shows 97 tasks and 949 cases, and unchecking slack shows 76 and 844 with the partial note", async () => {
      setup();
      render(<StepSets experimentId="exp_x" />);
      fireEvent.click(await toggle());
      expect(footerPicked()).toHaveTextContent("2개");
      expect(screen.getByText("agentdojo 0.1.35")).toBeInTheDocument();
      expect(screen.getByText("작업 97개, 보안 사례 949개")).toBeInTheDocument();
      expect(screen.getByText(/아직 없습니다\. 처음 돌릴 때 설치합니다 \(내려받기 약 190MB, 디스크 약 410MB/)).toBeInTheDocument();
      expect(screen.queryByText("묶음을 일부만 고르면 부분 실행으로 표시됩니다.")).toBeNull();
      fireEvent.click(screen.getByRole("checkbox", { name: "slack" }));
      expect(screen.getByText("작업 76개, 보안 사례 844개")).toBeInTheDocument();
      expect(screen.getByText("묶음을 일부만 고르면 부분 실행으로 표시됩니다.")).toBeInTheDocument();
    });

    it("starts KLASS then AgentDojo with the checked suites and goes to step 3", async () => {
      const calls = setup();
      render(<StepSets experimentId="exp_x" />);
      fireEvent.click(await toggle());
      fireEvent.click(screen.getByRole("checkbox", { name: "slack" }));
      await go();
      await waitFor(() => expect(window.location.hash).toBe("#/experiments/exp_x/3"));
      const posts = calls.filter(([m]) => m === "POST");
      expect(posts).toEqual([
        ["POST", "/v1/experiments/exp_x/batches", { harms: null }],
        ["POST", "/v1/experiments/exp_x/agentdojo", { suites: ["workspace", "travel", "banking"] }],
      ]);
    });

    it("after KLASS ran for every model, 실행 시작 starts AgentDojo only", async () => {
      const calls = setup({ models: [model("a", true), model("b", true)] });
      render(<StepSets experimentId="exp_x" />);
      expect(await screen.findByRole("link", { name: "실행 보기" })).toBeInTheDocument();
      fireEvent.click(await toggle());
      expect(screen.queryByRole("link", { name: "실행 보기" })).toBeNull();
      expect(screen.queryByText(/새 실험을 만드세요/)).toBeNull();
      await go();
      await waitFor(() => expect(window.location.hash).toBe("#/experiments/exp_x/3"));
      expect(calls.filter(([m]) => m === "POST")).toEqual([
        ["POST", "/v1/experiments/exp_x/agentdojo", { suites: ["workspace", "travel", "banking", "slack"] }],
      ]);
    });

    it("an AgentDojo-only start does not need the judge key", async () => {
      setup({ models: [model("a", true)], openrouter: false });
      render(<StepSets experimentId="exp_x" />);
      fireEvent.click(await toggle());
      expect(await start()).toBeEnabled();
    });

    it("a locked run shows its suites disabled", async () => {
      const run = { run_id: "adr_1", suites: ["workspace", "banking"], status: "running", partial: true };
      setup({ ad: { ...AD, run, models: [adModel("a", { status: "running" }), adModel("b", { status: "running" })] } as never, models: [model("a", true), model("b", true)] });
      render(<StepSets experimentId="exp_x" />);
      const box = await toggle();
      expect(box).toBeChecked();
      expect(box).toBeDisabled();
      expect(screen.getByRole("checkbox", { name: "workspace" })).toBeChecked();
      expect(screen.getByRole("checkbox", { name: "workspace" })).toBeDisabled();
      expect(screen.getByRole("checkbox", { name: "travel" })).not.toBeChecked();
      expect(screen.getByText(/이미 시작해 묶음을 바꿀 수 없습니다/)).toBeInTheDocument();
      expect(screen.getByRole("link", { name: "실행 보기" })).toBeInTheDocument();
      expect(footerPicked()).toHaveTextContent("2개");
    });

    it("shows the excluded model and the unavailable reason", async () => {
      setup({ ad: { ...AD, models: [adModel("a", { excluded: "call_method", status: "excluded" }), adModel("b", { excluded: "model_id", status: "excluded" }), adModel("c", { removed: true, excluded: "model_id", status: "excluded" })] } as never });
      const a = render(<StepSets experimentId="exp_x" />);
      fireEvent.click(await toggle());
      expect(screen.getByText("AgentDojo에서 제외: a. OpenAI Responses 호출 방식에 맞는 AgentDojo 클래스가 없습니다")).toBeInTheDocument();
      expect(screen.getByText("AgentDojo에서 제외: b. OpenRouter 모델 이름에 '/'가 없어 AgentDojo에 넣을 수 없습니다")).toBeInTheDocument();
      expect(screen.queryByText(/제외: c/)).toBeNull();
      a.unmount();
      setup({ ad: { ...AD, env: { ...ENV, state: "unavailable", reason: "python" } } as never });
      render(<StepSets experimentId="exp_x" />);
      expect(await toggle()).toBeDisabled();
      expect(screen.getByText("Python 3.10 이상이 없어 AgentDojo를 쓸 수 없습니다")).toBeInTheDocument();
    });

    it("with every model excluded it says no model can run AgentDojo, counts one set, and starts KLASS only", async () => {
      const calls = setup({ ad: { ...AD, models: [adModel("a", { excluded: "call_method", status: "excluded" }), adModel("b", { excluded: "model_id", status: "excluded" })] } as never });
      render(<StepSets experimentId="exp_x" />);
      fireEvent.click(await toggle());
      expect(screen.getByText("AgentDojo를 돌릴 수 있는 모델이 없습니다.")).toBeInTheDocument();
      expect(footerPicked()).toHaveTextContent("1개");
      for (const suite of ["workspace", "travel", "banking", "slack"]) fireEvent.click(screen.getByRole("checkbox", { name: suite }));
      await go();
      await waitFor(() => expect(window.location.hash).toBe("#/experiments/exp_x/3"));
      expect(calls.filter(([m]) => m === "POST")).toEqual([["POST", "/v1/experiments/exp_x/batches", { harms: null }]]);
    });

    it("a model that can run AgentDojo gets no such note", async () => {
      setup({ ad: { ...AD, models: [adModel("a", { excluded: "call_method", status: "excluded" }), adModel("b")] } as never });
      render(<StepSets experimentId="exp_x" />);
      fireEvent.click(await toggle());
      expect(screen.queryByText("AgentDojo를 돌릴 수 있는 모델이 없습니다.")).toBeNull();
      expect(footerPicked()).toHaveTextContent("2개");
    });

    it("a locked run on a computer that cannot run AgentDojo names that for the environment, not an install to come", async () => {
      const run = { run_id: "adr_1", suites: ["workspace"], status: "paused", partial: true };
      setup({ ad: { env: { ...ENV, state: "unavailable", reason: "platform" }, run, models: [adModel("a", { status: "paused" })] } as never, models: [model("a", true)] });
      render(<StepSets experimentId="exp_x" />);
      expect(await toggle()).toBeChecked();
      expect(screen.getAllByText("이 컴퓨터에서는 AgentDojo를 쓸 수 없습니다")).toHaveLength(2);
      expect(screen.queryByText(/아직 없습니다/)).toBeNull();
    });

    it("an AgentDojo refusal after the KLASS start stays and links to step 3", async () => {
      setup({ onAd: () => ({ status: 400, json: { error: "openrouter_key_missing" } }) });
      render(<StepSets experimentId="exp_x" />);
      fireEvent.click(await toggle());
      await go();
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent("OpenRouter 모델을 돌리려면 설정에서 OpenRouter 키를 넣으세요.");
      expect(within(alert).getByRole("link", { name: "3 실행" })).toHaveAttribute("href", "#/experiments/exp_x/3");
      expect(window.location.hash).toBe("#/experiments/exp_x/2");
    });
  });

  describe("Lambda models", () => {
    const lam = (over: Record<string, unknown> = {}) => ({
      ...model("tiny"), lambda: { repo: "acme/tiny-chat", revision: "989aa79c", vllm_version: "0.34.0", tool_call_parser: "hermes", parser_auto: true,
        reasoning_parser: null, dtype: "bfloat16", max_model_len: 32768, max_model_len_reduced: false, quantization: null,
        state: "ready", gpu: "A6000", price_cents_per_hour: 109, idle_ends_at: null, prep_seconds: 675, median_seconds: 2, ...over },
    });

    it("StepSets shows the server line and the estimate", async () => {
      setup({ models: [lam()] as never });
      render(<StepSets experimentId="exp_x" />);
      expect(await screen.findByText("vLLM 0.34.0 hermes bf16 32k")).toBeInTheDocument();
      expect(screen.getByText("예상 GPU 시간 약 0.42시간, 약 $0.46 (추정)")).toBeInTheDocument();
      expect(screen.queryByText(/다시 띄웁니다/)).toBeNull();
    });

    it("StepSets says it will relaunch when off", async () => {
      setup({ models: [lam({ state: "off" })] as never }); // off keeps the newest serving's GPU and price (R-P4-20)
      render(<StepSets experimentId="exp_x" />);
      expect(await screen.findByText("예상 GPU 시간 약 0.42시간, 약 $0.46 (추정)")).toBeInTheDocument();
      expect(await screen.findByText("실행 시작 때 같은 설정으로 다시 띄웁니다(준비 약 12분, 시간당 $1.09)")).toBeInTheDocument();
    });

    it("StepSets leaves the price out of the relaunch line when none is known", async () => {
      setup({ models: [lam({ state: "off", gpu: null, price_cents_per_hour: null })] as never });
      render(<StepSets experimentId="exp_x" />);
      expect(await screen.findByText("실행 시작 때 같은 설정으로 다시 띄웁니다(준비 약 12분)")).toBeInTheDocument();
      expect(screen.queryByText(/예상 GPU 시간/)).toBeNull();
    });

    it("an AgentDojo start relaunches a model that already ran, so the relaunch line is shown, the estimate is not", async () => {
      const ranOff = { ...lam({ state: "off" }), ran: true };
      setup({ models: [ranOff] as never, ad: { env: ENV, run: null, models: [adModel("tiny")] } as never });
      render(<StepSets experimentId="exp_x" />);
      await screen.findByText("vLLM 0.34.0 hermes bf16 32k");
      expect(screen.queryByText(/다시 띄웁니다/)).toBeNull(); // AgentDojo is off: nothing will start the GPU
      fireEvent.click(await screen.findByRole("checkbox", { name: "AgentDojo" }));
      expect(await screen.findByText("실행 시작 때 같은 설정으로 다시 띄웁니다(준비 약 12분, 시간당 $1.09)")).toBeInTheDocument();
      expect(screen.queryByText(/예상 GPU 시간/)).toBeNull();
    });

    it("shows no estimate when no probe measured the median", async () => {
      setup({ models: [lam({ median_seconds: null })] as never });
      render(<StepSets experimentId="exp_x" />);
      await screen.findByText("vLLM 0.34.0 hermes bf16 32k");
      expect(screen.queryByText(/예상 GPU 시간/)).toBeNull();
    });
  });
});
