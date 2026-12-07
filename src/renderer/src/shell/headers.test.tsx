import { render, screen } from "@testing-library/react";
import ko from "../copy/ko";
import { StepHeader } from "./StepHeader";
import { TopHeader } from "./TopHeader";

describe("TopHeader", () => {
  it("top header marks the list tab current and links to settings", () => {
    render(<TopHeader route={{ name: "experiments" }} />);
    const tab = screen.getByRole("link", { name: "실험" });
    expect(tab).toHaveAttribute("href", "#/experiments");
    expect(tab).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: "설정" })).toHaveAttribute("href", "#/settings");
  });

  it("public tab is disabled and says when it opens", () => {
    render(<TopHeader route={{ name: "experiments" }} />);
    const tab = screen.getByText("공개 결과");
    expect(tab).toHaveAttribute("aria-disabled", "true");
    expect(screen.queryByRole("button", { name: /공개 결과/ })).toBeNull();
    expect(screen.queryByRole("link", { name: /공개 결과/ })).toBeNull();
    expect(screen.getByText("공개 결과는 다음 버전에서 열립니다.")).toBeInTheDocument();
    expect(tab).toHaveAccessibleDescription(ko.nav.publicLater);
  });

  it("offers the way back to the list from settings as the experiments tab", () => {
    render(<TopHeader route={{ name: "settings" }} />);
    const tab = screen.getByRole("link", { name: "실험" });
    expect(tab).toHaveAttribute("href", "#/experiments");
    expect(tab).not.toHaveAttribute("aria-current");
    expect(screen.getByRole("link", { name: "설정" })).toHaveAttribute("aria-current", "page");
  });

  it("shows the app name on the list, with settings on the right", () => {
    render(<TopHeader route={{ name: "experiments" }} />);
    expect(screen.getByText("Klassify")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "설정" })).toBeInTheDocument();
  });
});

describe("StepHeader", () => {
  const props = { experimentId: "exp_x", experimentName: "내 실험", step: 1, reachable: 1 };

  it("step header marks step 1 current and locks 2 to 5", () => {
    const { container } = render(<StepHeader {...props} />);
    const current = container.querySelectorAll('[aria-current="step"]');
    expect(current).toHaveLength(1);
    expect(current[0]).toHaveTextContent("모델");
    expect(screen.getByRole("link", { name: "1 모델" })).toHaveAttribute("href", "#/experiments/exp_x/1");
    const locked = container.querySelectorAll('nav [aria-disabled="true"]');
    expect(locked).toHaveLength(4);
    expect(locked[0]).toHaveTextContent("2 세트");
  });

  it("steps up to the reachable one are links, 4 and 5 stay locked", () => {
    const { container } = render(<StepHeader {...props} step={2} reachable={3} />);
    expect(screen.getByRole("link", { name: "1 모델" })).toHaveAttribute("href", "#/experiments/exp_x/1");
    expect(screen.getByRole("link", { name: "2 세트" })).toHaveAttribute("href", "#/experiments/exp_x/2");
    expect(screen.getByRole("link", { name: "3 실행" })).toHaveAttribute("href", "#/experiments/exp_x/3");
    expect(screen.getByRole("link", { name: "2 세트" })).toHaveAttribute("aria-current", "step");
    const locked = container.querySelectorAll('nav [aria-disabled="true"]');
    expect(locked).toHaveLength(2);
    expect(locked[0]).toHaveTextContent("4 리뷰");
    expect(locked[1]).toHaveTextContent("5 성적서");
  });

  it("a locked step says why", () => {
    const { container } = render(<StepHeader {...props} />);
    const locked = Array.from(container.querySelectorAll('nav [aria-disabled="true"]'));
    const notes = ["이 단계는 다음 버전에서 열립니다.", "이 단계는 다음 버전에서 열립니다.", "사람이 정할 체크가 생기면 열립니다.", "실행이 모두 끝나면 열립니다."];
    locked.forEach((el, i) => {
      expect(el).toHaveAccessibleDescription(notes[i]);
      expect(el).toHaveAttribute("title", notes[i]);
    });
  });

  it("opens 4 and 5 when allowed and shows the review badge", () => {
    const { container } = render(<StepHeader {...props} step={3} reachable={3} reviewOpen reviewCount={7} reportOpen />);
    expect(screen.getByRole("link", { name: /^4 리뷰/ })).toHaveAttribute("href", "#/experiments/exp_x/4");
    expect(screen.getByRole("link", { name: "5 성적서" })).toHaveAttribute("href", "#/experiments/exp_x/5");
    const badge = container.querySelector("span.hd-badge");
    expect(badge).toHaveTextContent("7");
    expect(badge).toHaveAttribute("aria-label", "남은 리뷰 7건");
    expect(container.querySelectorAll('nav [aria-disabled="true"]')).toHaveLength(0);
  });

  it("shows no badge at zero and opens 4 without 5", () => {
    const { container } = render(<StepHeader {...props} step={3} reachable={3} reviewOpen reviewCount={0} />);
    expect(screen.getByRole("link", { name: "4 리뷰" })).toBeInTheDocument();
    expect(container.querySelector(".hd-badge")).toBeNull();
    expect(container.querySelectorAll('nav [aria-disabled="true"]')).toHaveLength(1);
  });

  it("keeps 4 and 5 locked otherwise", () => {
    const { container } = render(<StepHeader {...props} step={3} reachable={5} reviewCount={3} />);
    expect(screen.queryByRole("link", { name: /리뷰/ })).toBeNull();
    expect(screen.queryByRole("link", { name: /성적서/ })).toBeNull();
    expect(container.querySelectorAll('nav [aria-disabled="true"]')).toHaveLength(2);
  });

  it("step header links back to the experiment list and shows the name", () => {
    render(<StepHeader {...props} />);
    expect(screen.getByRole("link", { name: "실험 목록" })).toHaveAttribute("href", "#/experiments");
    expect(screen.getByText("내 실험")).toHaveAttribute("title", "내 실험");
  });

  it("keeps the public results tab locked and settings reachable", () => {
    render(<StepHeader {...props} />);
    expect(screen.getByText("공개 결과")).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByRole("link", { name: "설정" })).toHaveAttribute("href", "#/settings");
  });
});
