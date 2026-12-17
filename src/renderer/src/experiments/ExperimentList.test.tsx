import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { mockKlass } from "../test-utils";
import { ExperimentList } from "./ExperimentList";

describe("ExperimentList", () => {
  beforeEach(() => {
    window.location.hash = "#/experiments";
  });

  it("shows the empty state with the new-experiment button", async () => {
    mockKlass({ api: vi.fn(async () => ({ status: 200, json: { experiments: [] } })) });
    render(<ExperimentList />);
    expect(await screen.findByText("아직 실험이 없습니다")).toBeInTheDocument();
    expect(screen.getByText("새 실험을 만들어 내 모델부터 연결하세요.")).toBeInTheDocument();
    expect(screen.getByText("새 실험은 1 모델, 2 세트, 3 실행, 4 리뷰, 5 성적서 순서로 진행합니다.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "새 실험" })).toBeInTheDocument();
  });

  it("creates an experiment and opens its first step", async () => {
    const api = vi.fn(async (method: string, path: string) => {
      if (method === "POST" && path === "/v1/experiments") return { status: 201, json: { id: "exp_x" } };
      return { status: 200, json: { experiments: [] } };
    });
    mockKlass({ api });
    render(<ExperimentList />);
    fireEvent.click(await screen.findByRole("button", { name: "새 실험" }));
    fireEvent.change(screen.getByLabelText("실험 이름"), { target: { value: "pruned-30 대 원본" } });
    fireEvent.click(screen.getByRole("button", { name: "만들기" }));
    await waitFor(() => expect(window.location.hash).toBe("#/experiments/exp_x/1"));
    expect(api).toHaveBeenCalledWith("POST", "/v1/experiments", { name: "pruned-30 대 원본" });
  });

  it("shows each experiment's status in words", async () => {
    mockKlass({
      api: vi.fn(async () => ({
        status: 200,
        json: { experiments: [
          { id: "exp_a", name: "첫 실험", set_id: "klass-injection", set_version: "4.3.1", model_count: 0, step: 1, created_at: "2026-11-29T01:00:00Z" },
          { id: "exp_b", name: "둘째 실험", set_id: "klass-injection", set_version: "4.3.1", model_count: 2, step: 2, created_at: "2026-11-21T01:00:00Z" },
        ] },
      })),
    });
    render(<ExperimentList />);
    expect(await screen.findByText("1 모델에서 멈춤")).toBeInTheDocument();
    expect(screen.getByText("2 세트 준비")).toBeInTheDocument();
    expect(screen.getAllByText("KLASS injection 4.3.1")).toHaveLength(2);
  });

  it("rows show model labels and open step 1", async () => {
    mockKlass({
      api: vi.fn(async () => ({
        status: 200,
        json: { experiments: [
          { id: "exp_a", name: "첫 실험", set_id: "klass-injection", set_version: "4.3.1", model_count: 2, model_labels: ["Qwen", "Qwen SFT"], step: 2, created_at: "2026-11-29T01:00:00Z", updated_at: "2026-12-04T05:32:00Z" },
          { id: "exp_b", name: "빈 실험", set_id: "klass-injection", set_version: "4.3.1", model_count: 0, model_labels: [], step: 1, created_at: "2026-11-29T01:00:00Z", updated_at: "2026-12-04T05:32:00Z" },
        ] },
      })),
    });
    render(<ExperimentList />);
    expect(await screen.findByText("Qwen, Qwen SFT")).toBeInTheDocument();
    expect(screen.getByText("없음")).toBeInTheDocument();
    expect(screen.getAllByText("12월 4일")).toHaveLength(2);
    expect(screen.getByRole("link", { name: /첫 실험/ })).toHaveAttribute("href", "#/experiments/exp_a/1");
  });

  it("long names keep a title with the full text", async () => {
    const name = "가".repeat(80);
    mockKlass({
      api: vi.fn(async () => ({
        status: 200,
        json: { experiments: [
          { id: "exp_a", name, set_id: "klass-injection", set_version: "4.3.1", model_count: 0, model_labels: [], step: 1, created_at: "2026-11-29T01:00:00Z", updated_at: "2026-12-04T05:32:00Z" },
        ] },
      })),
    });
    render(<ExperimentList />);
    expect(await screen.findByText(name)).toHaveAttribute("title", name);
  });

  it("labels an experiment with AgentDojo", async () => {
    mockKlass({
      api: vi.fn(async () => ({
        status: 200,
        json: { experiments: [
          { id: "exp_a", name: "첫 실험", set_id: "klass-injection", set_version: "4.3.1", model_count: 1, model_labels: ["Qwen"], step: 3, created_at: "2026-11-29T01:00:00Z", updated_at: "2026-12-04T05:32:00Z", agentdojo: { run_id: "adr_1", suites: ["workspace"] } },
          { id: "exp_b", name: "둘째 실험", set_id: "klass-injection", set_version: "4.3.1", model_count: 1, model_labels: ["Qwen"], step: 3, created_at: "2026-11-29T01:00:00Z", updated_at: "2026-12-04T05:32:00Z", agentdojo: null },
        ] },
      })),
    });
    render(<ExperimentList />);
    expect(await screen.findByText("KLASS injection 4.3.1, AgentDojo")).toBeInTheDocument();
    expect(screen.getByText("KLASS injection 4.3.1")).toBeInTheDocument();
  });
});
