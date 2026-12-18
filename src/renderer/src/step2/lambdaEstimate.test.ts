import { CALLS_PER_RUN, estimate } from "./lambdaEstimate";

describe("lambdaEstimate", () => {
  it("counts hours and dollars from the median and the runs", () => {
    expect(CALLS_PER_RUN).toBe(4);
    expect(estimate({ median_seconds: 2, runs: 757, cents_per_hour: 109 })).toEqual({ hours: 0.42, dollars: 0.46 });
  });

  it("is null without a measured median", () => {
    expect(estimate({ median_seconds: null, runs: 757, cents_per_hour: 109 })).toBeNull();
  });
});
