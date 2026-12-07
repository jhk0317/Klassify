import { createHash } from "crypto";
import { readFileSync } from "fs";
import { join } from "path";
import { FILES } from "../../../../scripts/fetch_fonts.mjs";

const fontsDir = join(__dirname, "..", "assets", "fonts");
const sha256 = (path: string): string => createHash("sha256").update(readFileSync(path)).digest("hex");

describe("bundled fonts", () => {
  it("bundled fonts match their pinned hashes", () => {
    for (const f of FILES) {
      expect(sha256(join(fontsDir, f.name)), f.name).toBe(f.sha256);
    }
    const interlude = FILES.find((f) => f.name === "Interlude-KoLatin.woff2");
    expect(interlude?.sha256).toBe("6ed5dd3e7558e13b02f62d5d39907db1ed268fae628d9433e952eff84b63871d");
  });

  it("base.css declares Interlude and D2Coding and no SUIT", () => {
    const css = readFileSync(join(__dirname, "base.css"), "utf8");
    expect(css).toContain('font-family: "Interlude"');
    expect(css).toContain('font-family: "D2Coding"');
    expect(css).not.toContain("SUIT");
  });
});
