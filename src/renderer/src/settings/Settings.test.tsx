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
