// @vitest-environment node
import { withToolPaths } from "./docker";

describe("withToolPaths", () => {
  it("appends the usual tool directories after the given PATH", () => {
    expect(withToolPaths("/usr/bin:/bin", "/Users/me")).toBe(
      "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin:/Applications/Docker.app/Contents/Resources/bin:/Users/me/.docker/bin",
    );
  });

  it("does not add a directory twice", () => {
    const out = withToolPaths("/usr/bin:/usr/local/bin").split(":");
    expect(out.filter((d) => d === "/usr/local/bin")).toHaveLength(1);
    expect(out).toContain("/opt/homebrew/bin");
  });

  it("adds the user's Docker CLI directory from the home given", () => {
    expect(withToolPaths("/usr/bin", "/Users/me").split(":")).toContain("/Users/me/.docker/bin");
  });

  it("works without a PATH", () => {
    expect(withToolPaths(undefined).startsWith("/opt/homebrew/bin")).toBe(true);
  });
});
