// @vitest-environment node
import { execFileSync } from "child_process";
import { mkdtempSync, readFileSync, writeFileSync } from "fs";
import { tmpdir } from "os";
import { join } from "path";
import { describe, expect, it } from "vitest";
import { adhocEntitlements } from "../../scripts/entitlements.mjs";

const KEY = "com.apple.security.cs.disable-library-validation";
const read = (name: string) => readFileSync(join(__dirname, "../../build", name), "utf8");
const count = (xml: string) => xml.split(`<key>${KEY}</key>`).length - 1;
const lint = (xml: string) => {
  const file = join(mkdtempSync(join(tmpdir(), "klassify-plist-")), "e.plist");
  writeFileSync(file, xml);
  execFileSync("plutil", ["-lint", file], { stdio: "pipe" });
};

describe("release entitlements", () => {
  const inherit = read("entitlements.mac.inherit.plist");
  const main = read("entitlements.mac.plist");

  it("the nested binaries may load the environment's wheels and keep JIT", () => {
    expect(inherit).toMatch(new RegExp(`<key>${KEY}</key>\\s*<true/>`));
    expect(inherit).toContain("<key>com.apple.security.cs.allow-jit</key>");
  });

  it("the main app binary keeps library validation", () => {
    expect(main).not.toContain(KEY);
    expect(main).toContain("<key>com.apple.security.cs.allow-jit</key>");
  });
});

describe("adhocEntitlements", () => {
  it("adds the key once to the main plist and leaves the inherit plist's single key alone", () => {
    const main = adhocEntitlements(read("entitlements.mac.plist"));
    const inherit = adhocEntitlements(read("entitlements.mac.inherit.plist"));
    expect(count(main)).toBe(1);
    expect(count(inherit)).toBe(1);
    expect(main).toContain("<key>com.apple.security.cs.allow-jit</key>");
    expect(inherit).toContain("<key>com.apple.security.cs.allow-jit</key>");
    if (process.platform === "darwin") {
      lint(main);
      lint(inherit);
    }
  });

  it("is idempotent", () => {
    const once = adhocEntitlements(read("entitlements.mac.plist"));
    expect(adhocEntitlements(once)).toBe(once);
  });

  it("refuses a plist with no dict", () => {
    expect(() => adhocEntitlements("<plist/>")).toThrow(/closing dict/);
  });
});
