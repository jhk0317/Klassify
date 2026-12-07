import { readFileSync, readdirSync, statSync } from "fs";
import { join } from "path";

const LIGHT: Record<string, string> = {
  "--bg": "#FFFFFF", "--fill": "#F6F6F6", "--fill2": "#EDEDED", "--line": "#E0E0E0",
  "--ink": "#000000", "--ink2": "#474747", "--ink3": "#6B6B6B", "--inv": "#FFFFFF",
  "--held": "#C6C6C6", "--fail": "#858585", "--wait": "#EDEDED", "--sig": "#EE5A00",
  "--sigt": "#BA4A00", "--badge": "#BA4A00", "--onbadge": "#FFFFFF", "--sigbg": "#FFF0E6",
};
const DARK: Record<string, string> = {
  "--bg": "#000000", "--fill": "#171717", "--fill2": "#262626", "--line": "#3A3A3A",
  "--ink": "#FFFFFF", "--ink2": "#C6C6C6", "--ink3": "#858585", "--inv": "#000000",
  "--held": "#3A3A3A", "--fail": "#858585", "--wait": "#171717", "--sig": "#FF7A2E",
  "--sigt": "#FF7A2E", "--badge": "#FF7A2E", "--onbadge": "#000000", "--sigbg": "#2B1709",
};

const root = join(__dirname, "..");
const tokens = readFileSync(join(__dirname, "tokens.css"), "utf8");
const darkStart = tokens.indexOf("prefers-color-scheme: dark");
const lightBlock = tokens.slice(0, darkStart);
const darkBlock = tokens.slice(darkStart);

function decl(block: string, name: string): string | undefined {
  return block.match(new RegExp(`${name}:\\s*([^;]+);`))?.[1].trim().toUpperCase();
}
function cssFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((f) => {
    const p = join(dir, f);
    return statSync(p).isDirectory() ? cssFiles(p) : p.endsWith(".css") ? [p] : [];
  });
}

describe("tokens.css", () => {
  it("light theme has every spec value", () => {
    for (const [k, v] of Object.entries(LIGHT)) expect(decl(lightBlock, k), k).toBe(v);
  });
  it("dark theme has every spec value", () => {
    for (const [k, v] of Object.entries(DARK)) expect(decl(darkBlock, k), k).toBe(v);
  });
  it("names both fonts and the radii", () => {
    expect(tokens).toContain('--font-text: "Interlude", system-ui, sans-serif');
    expect(tokens).toContain('--font-code: "D2Coding", ui-monospace, monospace');
    for (const r of ["--r-pill: 999px", "--r-panel: 24px", "--r-box: 16px", "--r-input: 12px"])
      expect(tokens).toContain(r);
  });
  it("old token names are gone", () => {
    const files = cssFiles(__dirname);
    expect(files.length).toBeGreaterThan(0);
    for (const f of files) {
      const css = readFileSync(f, "utf8");
      for (const old of ["--now", "--breach", "--pass", "--ufail", "--pending", "--ink4", "--line2"])
        expect(css.includes(old), `${f} ${old}`).toBe(false);
    }
  });
  it("no colour literals outside tokens.css", () => {
    const files = cssFiles(root).filter((p) => !p.endsWith("tokens.css"));
    expect(files.length).toBeGreaterThan(0);
    for (const f of files) {
      const css = readFileSync(f, "utf8");
      expect(css, f).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
      expect(css, f).not.toMatch(/rgba?\(|hsla?\(/);
    }
  });
});
