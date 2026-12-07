import { fireEvent, render, screen } from "@testing-library/react";
import { SectionHead } from "./SectionHead";
import { Segmented } from "./Segmented";
import { StatusMark } from "./StatusMark";
import { Button } from "./Button";
import { FormField } from "./FormField";
import { SettingRow } from "./SettingRow";
import { Chip } from "./Chip";
import { PageHead } from "./PageHead";

describe("SectionHead", () => {
  it("renders meta items as separate spans with no separator characters", () => {
    const { container } = render(<SectionHead label="모델" meta={["2개", "샘플"]} />);
    const meta = container.querySelector(".meta")!;
    expect(meta.querySelectorAll(":scope > span")).toHaveLength(2);
    expect(meta.textContent).not.toContain("·");
    expect(meta.textContent).not.toContain("/");
    expect(screen.getByText("모델")).toBeInTheDocument();
  });
});

describe("Segmented", () => {
  it("calls onChange with the clicked value and ignores disabled options", () => {
    const onChange = vi.fn();
    render(
      <Segmented
        options={[
          { value: "a", label: "에이" },
          { value: "b", label: "비", disabled: true },
        ]}
        value="a"
        onChange={onChange}
      />,
    );
    fireEvent.click(screen.getByText("비"));
    expect(onChange).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("에이"));
    expect(onChange).toHaveBeenCalledWith("a");
  });
});

describe("StatusMark", () => {
  it("carries its tone as a class", () => {
    const { container } = render(<StatusMark tone="fail">실패</StatusMark>);
    expect(container.firstElementChild).toHaveClass("fail");
    expect(screen.getByText("실패")).toBeInTheDocument();
  });
});

describe("Button", () => {
  it("applies the variant class", () => {
    render(<Button variant="primary">만들기</Button>);
    expect(screen.getByRole("button", { name: "만들기" })).toHaveClass("primary");
  });
});

describe("Button defaults", () => {
  it("Button defaults to secondary", () => {
    render(<Button>취소</Button>);
    expect(screen.getByRole("button", { name: "취소" })).toHaveClass("btn", "secondary");
  });
});

describe("FormField", () => {
  it("FormField ties its label to the input and announces the error", () => {
    render(
      <FormField label="주소" htmlFor="url" help="https로 시작" error="주소가 올바르지 않습니다">
        <input id="url" className="input" />
      </FormField>,
    );
    expect(screen.getByLabelText("주소")).toBe(document.getElementById("url"));
    expect(screen.getByRole("alert")).toHaveTextContent("주소가 올바르지 않습니다");
    expect(screen.getByText("https로 시작")).toBeInTheDocument();
  });
});

describe("FormField without htmlFor", () => {
  it("labels a group of non-controls by name", () => {
    render(
      <FormField label="공식 조건">
        <span>온도 0</span>
      </FormField>,
    );
    const group = screen.getByRole("group", { name: "공식 조건" });
    expect(group).toHaveTextContent("온도 0");
    expect(document.querySelector("label")).toBeNull();
  });
});

describe("SettingRow", () => {
  it("SettingRow shows name and hint", () => {
    const { container } = render(<SettingRow name="저장 위치" hint="결과가 쌓이는 곳"><button>바꾸기</button></SettingRow>);
    expect(container.querySelector("[data-row]")).not.toBeNull();
    expect(screen.getByText("저장 위치")).toBeInTheDocument();
    expect(screen.getByText("결과가 쌓이는 곳")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "바꾸기" })).toBeInTheDocument();
  });
});

describe("Chip", () => {
  it("Chip sig carries the sig class", () => {
    render(<><Chip tone="sig">키 없음</Chip><Chip>보통</Chip></>);
    expect(screen.getByText("키 없음")).toHaveClass("chip", "sig");
    expect(screen.getByText("보통")).not.toHaveClass("sig");
  });
});

describe("PageHead", () => {
  it("PageHead renders one h1 and its actions", () => {
    render(<PageHead title="실험" lead="설명" actions={<button>새 실험</button>} />);
    expect(screen.getAllByRole("heading", { level: 1 })).toHaveLength(1);
    expect(screen.getByText("설명")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "새 실험" })).toBeInTheDocument();
  });
});

describe("Segmented tablist", () => {
  it("Segmented tablist mode uses tab roles", () => {
    render(<Segmented mode="tablist" label="화면" options={[{ value: "a", label: "에이" }, { value: "b", label: "비" }]} value="b" onChange={() => {}} />);
    expect(screen.getByRole("tablist", { name: "화면" })).toBeInTheDocument();
    const tabs = screen.getAllByRole("tab");
    expect(tabs).toHaveLength(2);
    expect(tabs[1]).toHaveAttribute("aria-selected", "true");
    expect(tabs[0]).toHaveAttribute("aria-selected", "false");
  });

  it("arrow keys move between enabled tabs, wrapping, and select them", () => {
    const onChange = vi.fn();
    const options = [{ value: "a", label: "에이" }, { value: "b", label: "비", disabled: true }, { value: "c", label: "씨" }];
    render(<Segmented mode="tablist" label="화면" options={options} value="a" onChange={onChange} />);
    const tabs = screen.getAllByRole("tab");
    expect(tabs[0]).toHaveAttribute("tabindex", "0");
    expect(tabs[2]).toHaveAttribute("tabindex", "-1");
    fireEvent.keyDown(tabs[0], { key: "ArrowRight" });
    expect(onChange).toHaveBeenLastCalledWith("c");
    expect(tabs[2]).toHaveFocus();
    fireEvent.keyDown(tabs[0], { key: "ArrowLeft" });
    expect(onChange).toHaveBeenLastCalledWith("c");
  });
});
