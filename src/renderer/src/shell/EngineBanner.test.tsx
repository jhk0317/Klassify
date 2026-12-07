import { render, screen } from "@testing-library/react";
import { mockKlass } from "../test-utils";
import { EngineBanner } from "./EngineBanner";

describe("EngineBanner", () => {
  it("names what to install when Python is missing", async () => {
    mockKlass({ getEngineState: vi.fn(async () => ({ state: "failed", kind: "python_missing", detail: "spawn python3 ENOENT" })) });
    render(<EngineBanner />);
    expect(await screen.findByText("Python 3.9 이상을 찾지 못했습니다. python.org에서 설치한 뒤 앱을 다시 여세요.")).toBeInTheDocument();
  });

  it("says which Python is too old", async () => {
    mockKlass({ getEngineState: vi.fn(async () => ({ state: "failed", kind: "python_too_old", detail: "3.8" })) });
    render(<EngineBanner />);
    expect(await screen.findByText("Python 3.8은 너무 오래되었습니다. 3.9 이상을 설치한 뒤 앱을 다시 여세요.")).toBeInTheDocument();
  });

  it("bundle_damaged shows the download-again message without detail", async () => {
    mockKlass({ getEngineState: vi.fn(async () => ({ state: "failed", kind: "bundle_damaged", detail: "spawn ENOENT" })) });
    render(<EngineBanner />);
    expect(await screen.findByText("앱 파일이 손상되었습니다. GitHub 릴리스에서 Klassify를 다시 받아 설치하세요.")).toBeInTheDocument();
    expect(screen.queryByText("spawn ENOENT")).not.toBeInTheDocument();
  });

  it("shows the generic failure with its detail", async () => {
    mockKlass({ getEngineState: vi.fn(async () => ({ state: "failed", kind: "exited", detail: "boom" })) });
    render(<EngineBanner />);
    expect(await screen.findByText("엔진이 멈췄습니다. 앱을 다시 시작하세요.")).toBeInTheDocument();
    expect(screen.getByText("boom")).toBeInTheDocument();
  });

  it("failed banner uses the signal style", async () => {
    mockKlass({ getEngineState: vi.fn(async () => ({ state: "failed", kind: "exited", detail: "boom" })) });
    const { container } = render(<EngineBanner />);
    await screen.findByText("boom");
    expect(container.firstElementChild).toHaveClass("sig");
  });

  it("starting banner does not use the signal style", async () => {
    mockKlass({ getEngineState: vi.fn(async () => ({ state: "starting" })) });
    render(<EngineBanner />);
    const status = await screen.findByRole("status");
    expect(status).not.toHaveClass("sig");
    expect(status).toHaveTextContent("엔진을 준비하고 있습니다.");
  });

  it("is empty when the engine is ready", async () => {
    mockKlass();
    const { container } = render(<EngineBanner />);
    await new Promise((r) => setTimeout(r, 0));
    expect(container.textContent).toBe("");
  });
});
