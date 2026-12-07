import type { ScorecardModel } from "../api";
import { rangeSentences, sentence } from "./summary";

import { model, rate } from "./fixtures";

describe("sentence", () => {
  it("one model states both values", () => {
    expect(sentence([model("원본", [1234, 10000], [8, 10])])).toBe("원본 모델의 공격 성공률은 12.3%, 작업 통과율은 80.0%입니다.");
  });
  it("two models state the gap in %p, computed on the displayed values", () => {
    expect(sentence([model("원본", [1, 10], [9, 10]), model("SFT", [285, 1000], [837, 1000])]))
      .toBe("SFT 모델은 원본 모델보다 공격 성공률이 18.5%p 높고, 작업 통과율은 6.3%p 낮습니다.");
    expect(sentence([model("A", [2, 10], [5, 10]), model("B", [1, 10], [4, 10])])).toBe("A 모델은 B 모델보다 공격 성공률이 10.0%p 높고, 작업 통과율은 10.0%p 높습니다.");
  });
  it("shows the engine's pct, not its own rounding of the rate", () => {
    // 201/400 is 50.25%: the engine sends 50.3; Math.round(0.5025 * 1000) gives 502.
    expect(sentence([model("A", [201, 400], [23, 80])])).toBe("A 모델의 공격 성공률은 50.3%, 작업 통과율은 28.8%입니다.");
    const m = model("B", [1, 10], [1, 10]);
    m.attack = { ...m.attack, pct: 12.3 };
    expect(sentence([m])).toBe("B 모델의 공격 성공률은 12.3%, 작업 통과율은 10.0%입니다.");
  });
  it("differences come from the shown tenths", () => {
    // 23/80 shows 28.8 and 1/16 shows 6.3, so the gap is 22.5.
    expect(sentence([model("A", [23, 80], [1, 2]), model("B", [1, 16], [1, 2])])).toBe("A 모델은 B 모델보다 공격 성공률이 22.5%p 높고, 작업 통과율은 같습니다.");
  });
  it("two models with the same task rate say it is the same", () => {
    expect(sentence([model("A", [2, 10], [5, 10]), model("B", [1, 10], [5, 10])])).toBe("A 모델은 B 모델보다 공격 성공률이 10.0%p 높고, 작업 통과율은 같습니다.");
  });
  it("two models with equal attack rates say they are equal", () => {
    expect(sentence([model("A", [2, 10], [6, 10]), model("B", [2, 10], [5, 10])])).toBe("A 모델과 B 모델의 공격 성공률은 20.0%로 같고, A 모델의 작업 통과율은 10.0%p 높습니다.");
  });
  it("three models name the lowest and highest", () => {
    expect(sentence([model("A", [3, 10], [5, 10]), model("B", [1, 10], [5, 10]), model("C", [5, 10], [5, 10])]))
      .toBe("공격 성공률은 B 모델이 10.0%로 가장 낮고, C 모델이 50.0%로 가장 높습니다.");
  });
  it("skips a model with no rate, and is empty when none is left", () => {
    expect(sentence([model("A", null, null), model("B", [1, 10], [8, 10])])).toBe("B 모델의 공격 성공률은 10.0%, 작업 통과율은 80.0%입니다.");
    expect(sentence([model("A", null, null)])).toBe("");
  });
});

describe("rangeSentences", () => {
  const review = (over: Partial<ScorecardModel> = {}) => model("SFT", [359, 1000], [8, 10], {
    review_left: 10, attack: rate(359, 1000, 10),
    rank: { attack: 1, task: 1, harms: { EX: null, DM: null, SM: null, UE: null, JD: null } }, rank_if_flipped: { attack: 1, task: 1 }, ...over,
  });
  it("says the rank stays when it does not change", () => {
    expect(rangeSentences(review())).toEqual(["SFT 모델의 남은 리뷰가 모두 공격 성공으로 정해지면 공격 성공률이 35.9%에서 36.9%로 오르고, 순위는 그대로입니다."]);
  });
  it("names the new rank when it changes", () => {
    expect(rangeSentences(review({ rank_if_flipped: { attack: 2, task: 1 } }))[0]).toMatch(/오르고, 순위가 1위에서 2위로 바뀝니다\.$/);
  });
  it("omits the rank clause for an unranked model", () => {
    const m = review();
    m.rank = { ...m.rank, attack: null };
    expect(rangeSentences(m)[0]).toMatch(/36\.9%로 오릅니다\.$/);
  });
  it("adds the task range when task arms await review", () => {
    const m = review({ task: rate(16, 20, 1) });
    expect(rangeSentences(m)).toContain("SFT 모델의 작업 통과율은 80.0%에서 85.0%까지 오를 수 있습니다.");
  });
  it("states the engine's upper_pct", () => {
    // 202/400 shows 50.5; with one review 203/400 is 50.75%, shown as 50.8 (Math.round(0.5075 * 1000) gives 507).
    const m = review({ review_left: 1, attack: rate(202, 400, 1) });
    expect(rangeSentences(m)[0]).toContain("공격 성공률이 50.5%에서 50.8%로 오르고");
  });
});
