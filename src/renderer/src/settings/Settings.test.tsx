import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { mockKlass } from "../test-utils";
import { Settings } from "./Settings";

const row = (name: string) => screen.getByText(name).closest("[data-row]") as HTMLElement;

describe("Settings", () => {
  it("cancelling a key edit returns focus to the row's button", async () => {
    mockKlass();
    render(<Settings />);
    const r0 = await screen.findByRole("button", { name: "Lambda 키 넣기" });
    fireEvent.click(r0);
    fireEvent.click(within(row("Lambda 키")).getByRole("button", { name: "취소" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Lambda 키 넣기" })).toHaveFocus());
  });

  it("shows key status from secretStatus", async () => {
    mockKlass({ secretStatus: vi.fn(async () => ({ openrouter: true, lambda: false, huggingface: false })) });
    render(<Settings />);
    await screen.findByText("저장됨");
    const r = row("OpenRouter 키");
    expect(within(r).getByText("저장됨")).toBeInTheDocument();
    expect(within(r).getByRole("button", { name: "바꾸기" })).toBeInTheDocument();
    expect(within(r).getByRole("button", { name: "지우기" })).toBeInTheDocument();
    expect(screen.getByText("판정기도 이 키로 부릅니다")).toBeInTheDocument();
    expect(within(row("Lambda 키")).getByText("없음")).toBeInTheDocument();
  });

  it("a missing key offers 넣기, then 저장 and 취소", async () => {
    const k = mockKlass();
    render(<Settings />);
    await screen.findByRole("button", { name: "Lambda 키 넣기" });
    const r = row("Lambda 키");
    fireEvent.click(within(r).getByRole("button", { name: "Lambda 키 넣기" }));
    const input = within(r).getByLabelText("Lambda 키") as HTMLInputElement;
    expect(input.type).toBe("password");
    expect(within(r).getByRole("button", { name: "저장" })).toBeDisabled();
    fireEvent.change(input, { target: { value: "secret_lambda_123" } });
    fireEvent.click(within(r).getByRole("button", { name: "저장" }));
    await waitFor(() => expect(k.setSecret).toHaveBeenCalledWith("lambda", "secret_lambda_123"));
    await waitFor(() => expect(within(r).queryByLabelText("Lambda 키")).not.toBeInTheDocument());
    expect(document.body.textContent).not.toContain("secret_lambda_123");

    fireEvent.click(within(r).getByRole("button", { name: "Lambda 키 넣기" }));
    expect(within(r).getByLabelText("Lambda 키")).toBeInTheDocument();
    fireEvent.click(within(r).getByRole("button", { name: "취소" }));
    expect(within(r).queryByLabelText("Lambda 키")).not.toBeInTheDocument();
    expect(within(r).getByRole("button", { name: "Lambda 키 넣기" })).toBeInTheDocument();
  });

  it("clears a saved key", async () => {
    const k = mockKlass({ secretStatus: vi.fn(async () => ({ openrouter: true, lambda: false, huggingface: false })) });
    render(<Settings />);
    await screen.findByText("저장됨");
    fireEvent.click(within(row("OpenRouter 키")).getByRole("button", { name: "지우기" }));
    await waitFor(() => expect(k.setSecret).toHaveBeenCalledWith("openrouter", null));
  });

  it("never renders a stored key value", async () => {
    mockKlass({ secretStatus: vi.fn(async () => ({ openrouter: true, lambda: true, huggingface: true })) });
    render(<Settings />);
    await screen.findAllByText("저장됨");
    expect(document.body.textContent).not.toMatch(/sk-|secret_|hf_/);
  });

  it("Docker missing explains the UE consequence in the signal colour", async () => {
    const k = mockKlass();
    render(<Settings />);
    expect(await screen.findByText("Docker를 찾지 못했습니다")).toBeInTheDocument();
    expect(screen.getByText("실행 도구를 쓰는 UE 사례 117개가 비공식으로 표시됩니다")).toHaveClass("sig");
    fireEvent.click(screen.getByRole("button", { name: "Docker 설치 안내" }));
    expect(k.openDockerGuide).toHaveBeenCalledWith();
  });

  it("Docker found shows its version", async () => {
    mockKlass({
      api: vi.fn(async (_m: string, path: string) => ({
        status: 200,
        json: path === "/v1/sandbox"
          ? { docker: { state: "ready", version: "27.1.1" } }
          : { engine_version: "engine-test", set: { id: "klass-injection", version: "4.3.1" }, probe_version: "probe-1", python: "3.12.0" },
      })),
    });
    render(<Settings />);
    expect(await screen.findByText("감지됨 27.1.1")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Docker 설치 안내" })).not.toBeInTheDocument();
  });

  const sandbox = (docker: object, image: object, extra: object = {}) => ({
    docker: { state: "ready", version: "27.1.1", arch: "arm64", mem_bytes: 2 * 2 ** 30, cpus: 2, ...docker },
    image: { state: "none", step: null, steps: null, step_name: null, reason: null, size_bytes: null, built_at: null, ...image },
    executor: { state: "ready", reason: null },
    runs_at_once: 2,
    owner: "klassify-abcd1234",
    ...extra,
  });
  const withSandbox = (get: () => unknown, extra: Record<string, unknown> = {}) =>
    mockKlass({
      api: vi.fn(async (method: string, path: string) => ({
        status: 200,
        json: path === "/v1/sandbox" && method === "GET" ? get()
          : path === "/v1/sandbox/prepare" ? sandbox({}, { state: "building", step: 1, steps: 5, step_name: "fakenet" })
          : { engine_version: "e", set: { id: "klass-injection", version: "4.3.1" }, probe_version: "p", python: "3" },
      })),
      ...extra,
    });

  it("Docker stopped says so and hints", async () => {
    withSandbox(() => sandbox({ state: "stopped" }, {}));
    render(<Settings />);
    expect(await screen.findByText("Docker가 꺼져 있습니다")).toBeInTheDocument();
    expect(screen.getByText("Docker Desktop이나 Colima를 켜면 다시 확인합니다")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "지금 만들기" })).toBeDisabled();
  });

  it("Docker unsupported says so", async () => {
    withSandbox(() => sandbox({ state: "unsupported" }, {}));
    render(<Settings />);
    expect(await screen.findByText("Linux 컨테이너를 쓰는 Docker가 필요합니다")).toBeInTheDocument();
  });

  it("Docker ready shows version, memory and runs at once", async () => {
    withSandbox(() => sandbox({}, {}));
    render(<Settings />);
    expect(await screen.findByText("감지됨 27.1.1")).toBeInTheDocument();
    expect(screen.getByText("메모리 2.0GB, 샌드박스 실행 한 번에 2개")).toBeInTheDocument();
  });

  it("image none shows the hint and 지금 만들기 calls prepare", async () => {
    const k = withSandbox(() => sandbox({}, {}));
    render(<Settings />);
    expect(await screen.findByText("Docker가 있으면 처음 실행할 때 만듭니다")).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "지금 만들기" }));
    await waitFor(() => expect(k.api).toHaveBeenCalledWith("POST", "/v1/sandbox/prepare", undefined));
    expect(await screen.findByText("만드는 중 1/5 가짜 인터넷")).toBeInTheDocument();
  });

  it("image building shows the step and 중단 calls cancel", async () => {
    const k = withSandbox(() => sandbox({}, { state: "building", step: 3, steps: 5, step_name: "base" }));
    render(<Settings />);
    expect(await screen.findByText("만드는 중 3/5 기본 이미지")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "지금 만들기" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "중단" }));
    await waitFor(() => expect(k.api).toHaveBeenCalledWith("DELETE", "/v1/sandbox/prepare", undefined));
  });

  it("image failed shows its reason and 지금 만들기", async () => {
    withSandbox(() => sandbox({}, { state: "failed", reason: "network" }));
    render(<Settings />);
    expect(await screen.findByText("인터넷에 닿지 못해 만들지 못했습니다")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "지금 만들기" })).toBeEnabled();
  });

  it("image failed with an unknown reason uses the generic copy", async () => {
    withSandbox(() => sandbox({}, { state: "failed", reason: null }));
    render(<Settings />);
    expect(await screen.findByText("만들지 못했습니다")).toBeInTheDocument();
  });

  it("image ready shows size and date, trimming nanoseconds", async () => {
    withSandbox(() => sandbox({}, { state: "ready", size_bytes: 1_540_000_000, built_at: "2026-12-17T10:20:30.123456789Z" }));
    render(<Settings />);
    expect(await screen.findByText(/^준비됨 1\.5 GB, 12월 17일$/)).toBeInTheDocument();
  });

  it("image stale offers to rebuild", async () => {
    withSandbox(() => sandbox({}, { state: "stale" }));
    render(<Settings />);
    expect(await screen.findByText("앱이 바뀌어 다시 만들어야 합니다")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "지금 만들기" })).toBeEnabled();
  });

  it("a failed executor shows its message in the signal colour", async () => {
    withSandbox(() => sandbox({}, { state: "ready" }, { executor: { state: "failed", reason: "x" } }));
    render(<Settings />);
    expect(await screen.findByText("샌드박스 실행기가 멈췄습니다. 앱을 다시 열어 보세요")).toHaveClass("sig");
  });

  describe("polling", () => {
    afterEach(() => vi.useRealTimers());
    const gets = (k: { api: unknown }) => (k.api as ReturnType<typeof vi.fn>).mock.calls.filter((c) => c[1] === "/v1/sandbox").length;

    it("polls every 2 s while building", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const k = withSandbox(() => sandbox({}, { state: "building", step: 1, steps: 5, step_name: "ca" }));
      render(<Settings />);
      await screen.findByText("만드는 중 1/5 인증서");
      const n = gets(k);
      await vi.advanceTimersByTimeAsync(4100);
      expect(gets(k)).toBeGreaterThanOrEqual(n + 2);
    });

    it("polls every 10 s otherwise, and keeps the last payload when a poll fails", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      let fail = false;
      const k = withSandbox(() => { if (fail) throw new Error("down"); return sandbox({}, {}); });
      render(<Settings />);
      await screen.findByText("감지됨 27.1.1");
      const n = gets(k);
      await vi.advanceTimersByTimeAsync(5000);
      expect(gets(k)).toBe(n);
      fail = true;
      await vi.advanceTimersByTimeAsync(5100);
      expect(gets(k)).toBe(n + 1);
      expect(screen.getByText("감지됨 27.1.1")).toBeInTheDocument();
    });
  });

  it("shows the data folder and opens it", async () => {
    const k = mockKlass();
    render(<Settings />);
    expect(await screen.findByText("/Users/me/Library/Application Support/Klassify/data")).toHaveClass("code");
    fireEvent.click(screen.getByRole("button", { name: "폴더 열기" }));
    expect(k.openDataDir).toHaveBeenCalled();
  });

  it("shows the four versions from health", async () => {
    mockKlass({
      api: vi.fn(async () => ({
        status: 200,
        json: { engine_version: "engine-3f9a1c0d2b7e", set: { id: "klass-injection", version: "4.3.1" }, probe_version: "probe-1", python: "3.12.4" },
      })),
    });
    render(<Settings />);
    expect(await screen.findByText("engine-3f9a1c0d2b7e")).toHaveClass("code");
    expect(within(row("세트")).getByText("KLASS injection 4.3.1")).toBeInTheDocument();
    expect(within(row("도구 호출 확인")).getByText("probe-1")).toBeInTheDocument();
    expect(within(row("Python")).getByText("3.12.4")).toBeInTheDocument();
  });
});
