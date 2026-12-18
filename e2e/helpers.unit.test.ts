// @vitest-environment node
// A unit test of the e2e helpers (vitest, never Playwright: playwright.config.ts ignores *.unit.test.ts).
import { mkdtempSync, writeFileSync } from "fs";
import { tmpdir } from "os";
import { join } from "path";
import { fakeCalls } from "./helpers";

describe("fakeCalls (M8)", () => {
  const dir = mkdtempSync(join(tmpdir(), "klass-e2e-calls-"));

  it("a missing calls file is no calls", () => {
    expect(fakeCalls(join(dir, "none.jsonl"))).toEqual([]);
  });

  it("skips only a last line still being written", () => {
    const file = join(dir, "partial.jsonl");
    writeFileSync(file, '{"path": "/a"}\n{"path": "/b"}\n{"path": "/');
    expect(fakeCalls(file)).toEqual([{ path: "/a" }, { path: "/b" }]);
  });

  it("a whole line that does not parse is an error, not no calls", () => {
    const file = join(dir, "broken.jsonl");
    writeFileSync(file, '{"path": "/a"}\nnot json\n{"path": "/c"}\n');
    expect(() => fakeCalls(file)).toThrow();
  });

  it("a read that fails for another reason than a missing file is an error", () => {
    expect(() => fakeCalls(dir)).toThrow(); // a directory: EISDIR
  });
});
