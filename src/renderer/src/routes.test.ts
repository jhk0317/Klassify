import { parseHash } from "./routes";

describe("parseHash", () => {
  it("parses the case route", () => {
    expect(parseHash("#/experiments/exp_x/3/r/42")).toEqual({ name: "case", id: "exp_x", resultId: "42" });
  });
  it("keeps the step routes", () => {
    expect(parseHash("#/experiments/exp_x/2")).toEqual({ name: "step", id: "exp_x", step: 2 });
    expect(parseHash("#/experiments/exp_x")).toEqual({ name: "step", id: "exp_x", step: 1 });
    expect(parseHash("#/settings")).toEqual({ name: "settings" });
  });
});
