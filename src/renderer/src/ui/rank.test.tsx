import { fireEvent, render, screen } from "@testing-library/react";
import { RankBars } from "./RankBars";
import { RankTable } from "./RankTable";

const items = [
  { id: "a", name: "모델 A", value: 8, lo: 5, hi: 12, rank: 1, note: "리뷰 3건 남음" },
  { id: "b", name: "모델 B", value: 20, lo: 15, hi: 26, rank: 2 },
  { id: "c", name: "모델 C", value: null, lo: null, hi: null, rank: null },
];

const cell = (rank: number | null, value: number | null) => ({ rank, value });
const row = (name: string, ranks: (number | null)[], extra = {}) => ({
  id: name,
  name,
  cells: ranks.map((r) => cell(r, 8)),
  ...extra,
});

/** Fails the test on React's duplicate-key warning, which means rows can be dropped or doubled on a re-sort. */
function noDuplicateKeys() {
  const spy = vi.spyOn(console, "error").mockImplementation(() => undefined);
  return () => {
    const dup = spy.mock.calls.some((c) => c.some((a) => typeof a === "string" && /same key/.test(a)));
    spy.mockRestore();
    expect(dup).toBe(false);
  };
}

describe("RankBars", () => {
  it("labels the chart with every value and rank", () => {
    render(<RankBars title="공격 성공률" items={items} better="low" scale={4} />);
    expect(screen.getByRole("img")).toHaveAttribute(
      "aria-label",
      "공격 성공률: 모델 A 8.0% 1위, 모델 B 20.0% 2위, 모델 C 값 없음 순위 없음",
    );
    expect(screen.getByText("이 실험의 모델")).toBeInTheDocument();
    expect(screen.getByText("95% 구간")).toBeInTheDocument();
    expect(screen.getByText("리뷰 3건 남음")).toHaveClass("kb-bars__note");
  });

  it("shows a dash and no bar for a null value", () => {
    const { container } = render(<RankBars title="t" items={items} better="low" scale={4} />);
    expect(container.querySelectorAll(".kb-bar")).toHaveLength(2);
    expect(screen.getByText("—")).toBeInTheDocument();
    expect(container.querySelectorAll(".kb-bars__rank")).toHaveLength(2);
  });
});

describe("two models with the same label", () => {
  // Two endpoints may serve the same model name: rows are keyed by endpoint, so a re-sort keeps each one's numbers.
  const a = { id: "ep_1", name: "같은 모델", value: 8, lo: 5, hi: 12, rank: 1 };
  const b = { id: "ep_2", name: "같은 모델", value: 20, lo: 15, hi: 26, rank: 2 };

  it("bars keep both after a re-sort", () => {
    const done = noDuplicateKeys();
    const { rerender, container } = render(<RankBars title="t" items={[a, b]} better="low" scale={4} />);
    rerender(<RankBars title="t" items={[b, a]} better="low" scale={4} />);
    expect(Array.from(container.querySelectorAll(".kb-bar__value")).map((e) => e.textContent)).toEqual(["20.0%", "8.0%"]);
    expect(container.querySelectorAll(".kb-bars__name")).toHaveLength(2);
    done();
  });

  it("table rows keep both after a re-sort", () => {
    const done = noDuplicateKeys();
    const sort = { col: 0, dir: "asc" as const };
    const r1 = { id: "ep_1", name: "같은 모델", cells: [cell(1, 8)] };
    const r2 = { id: "ep_2", name: "같은 모델", cells: [cell(2, 20)] };
    const { rerender, container } = render(<RankTable rows={[r1, r2]} sort={sort} onSort={() => {}} />);
    rerender(<RankTable rows={[r2, r1]} sort={sort} onSort={() => {}} />);
    expect(Array.from(container.querySelectorAll("tbody td")).map((e) => e.textContent)).toEqual(["2위20.0%", "1위8.0%"]);
    done();
  });
});

describe("RankBars geometry", () => {
  it("places bar, interval and value label by value * scale", () => {
    const { container } = render(
      <RankBars title="t" items={[{ id: "a", name: "A", value: 8, lo: 5, hi: 12, rank: 1 }]} better="low" scale={4} />,
    );
    expect(container.querySelector<HTMLElement>(".kb-bar")!.style.height).toBe("32px");
    const ci = container.querySelector<HTMLElement>(".kb-bar__ci")!;
    expect(ci.style.bottom).toBe("20px");
    expect(ci.style.height).toBe("28px");
    expect(container.querySelector<HTMLElement>(".kb-bar__value")!.style.bottom).toBe("52px");
    expect(container.querySelector<HTMLElement>(".kb-bars")!.style.height).toBe("70px");
  });

  it("draws a zero value as 0.0% with a zero-height bar", () => {
    const { container } = render(
      <RankBars title="t" items={[{ id: "a", name: "A", value: 0, lo: 0, hi: 3, rank: 1 }]} better="low" scale={4} />,
    );
    expect(screen.getByText("0.0%")).toBeInTheDocument();
    expect(container.querySelector<HTMLElement>(".kb-bar")!.style.height).toBe("0px");
    expect(screen.getByRole("img")).toHaveAttribute("aria-label", "t: A 0.0% 1위");
  });
});

describe("RankTable", () => {
  const sort = { col: 0, dir: "asc" as const };

  it("shades cells by rank and marks the held row", () => {
    const { container } = render(
      <RankTable
        rows={[
          row("A", [1, 2, 3, 4, 5, 9, 1]),
          { id: "B", name: "B", chip: { text: "오류가 많아 순위 보류", tone: "sig" }, cells: [cell(null, 12), cell(null, 1), cell(1, 1), cell(1, 1), cell(1, 1), cell(1, 1), cell(1, null)] },
        ]}
        sort={sort}
        onSort={() => {}}
      />,
    );
    for (const n of [1, 2, 3, 4, 5]) expect(container.querySelector(`.kb-rank--${n}`)).not.toBeNull();
    const held = container.querySelectorAll(".kb-rank--held");
    expect(held).toHaveLength(2);
    expect(held[0].textContent).toBe("12.0%");
    expect(screen.getByText("오류가 많아 순위 보류")).toHaveClass("chip", "sig");
    expect(screen.getByRole("rowheader", { name: /A/ })).toBeInTheDocument();
    expect(screen.getAllByText("—")).toHaveLength(1);
    expect(container.querySelector("th[aria-sort='ascending']")).not.toBeNull();
  });

  it("sorts by the clicked column header", () => {
    const onSort = vi.fn();
    render(<RankTable rows={[row("A", [1, 1, 1, 1, 1, 1, 1])]} sort={sort} onSort={onSort} />);
    fireEvent.click(screen.getByRole("button", { name: "EX 유출" }));
    expect(onSort).toHaveBeenCalledWith(1);
    expect(screen.getAllByRole("columnheader", { name: /./ }).filter((h) => h.hasAttribute("aria-sort"))).toHaveLength(1);
  });

  it("shows equal ranks for a tie and skips the next rank", () => {
    const one = (name: string, value: number, rank: number) => ({ id: name, name, cells: [cell(rank, value)] });
    const { container } = render(
      <RankTable rows={[one("A", 8, 1), one("B", 8, 1), one("C", 9, 3)]} sort={sort} onSort={() => {}} />,
    );
    const ranks = Array.from(container.querySelectorAll("tbody td .kb-rank")).map((c) => c.textContent);
    expect(ranks).toEqual(["1위8.0%", "1위8.0%", "3위9.0%"]);
    expect(container.querySelectorAll(".kb-rank--1")).toHaveLength(2);
    expect(container.querySelectorAll(".kb-rank--3")).toHaveLength(1);
    expect(screen.queryByText("2위")).toBeNull();
  });

  it("shows only a dash for a null value, without rank text", () => {
    const { container } = render(
      <RankTable rows={[{ id: "A", name: "A", cells: [cell(1, null)] }]} sort={sort} onSort={() => {}} />,
    );
    expect(container.querySelector("tbody td")!.textContent).toBe("—");
  });
});
