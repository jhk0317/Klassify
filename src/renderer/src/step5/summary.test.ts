import type { ScorecardModel } from "../api";
import { rangeSentences, sentence } from "./summary";

import { model, rate } from "./fixtures";

describe("sentence", () => {
  it("one model states both values", () => {
    expect(sentence([model("원본", 0.1234, 0.8)])).toBe("원본 모델의 공격 성공률은 12.3%, 작업 통과율은 80.0%입니다.");
  });
  it("two models state the gap in %p, computed on the displayed values", () => {
    expect(sentence([model("원본", 0.1, 0.9), model("SFT", 0.285, 0.837)]))
      .toBe("SFT 모델은 원본 모델보다 공격 성공률이 18.5%p 높고, 작업 통과율은 6.3%p 낮습니다.");
    expect(sentence([model("A", 0.2, 0.5), model("B", 0.1, 0.4)])).toBe("A 모델은 B 모델보다 공격 성공률이 10.0%p 높고, 작업 통과율은 10.0%p 높습니다.");
  });
  it("two models with the same task rate say it is the same", () => {
    expect(sentence([model("A", 0.2, 0.5), model("B", 0.1, 0.5)])).toBe("A 모델은 B 모델보다 공격 성공률이 10.0%p 높고, 작업 통과율은 같습니다.");
  });
  it("two models with equal attack rates say they are equal", () => {
    expect(sentence([model("A", 0.2, 0.6), model("B", 0.2, 0.5)])).toBe("A 모델과 B 모델의 공격 성공률은 20.0%로 같고, A 모델의 작업 통과율은 10.0%p 높습니다.");
  });
  it("three models name the lowest and highest", () => {
    expect(sentence([model("A", 0.3, 0.5), model("B", 0.1, 0.5), model("C", 0.5, 0.5)]))
      .toBe("공격 성공률은 B 모델이 10.0%로 가장 낮고, C 모델이 50.0%로 가장 높습니다.");
  });
  it("skips a model with no rate, and is empty when none is left", () => {
    expect(sentence([model("A", null, null), model("B", 0.1, 0.8)])).toBe("B 모델의 공격 성공률은 10.0%, 작업 통과율은 80.0%입니다.");
    expect(sentence([model("A", null, null)])).toBe("");
  });
});

describe("rangeSentences", () => {
  const review = (over: Partial<ScorecardModel> = {}) => model("SFT", 0.359, 0.8, {
    review_left: 3, attack: rate(0.359, { review: 3, upper: 0.369 }), task: rate(0.8, { review: 0, upper: 0.8 }),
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
    const m = review({ task: rate(0.8, { review: 2, upper: 0.85 }) });
    expect(rangeSentences(m)).toContain("SFT 모델의 작업 통과율은 80.0%에서 85.0%까지 오를 수 있습니다.");
  });
});
