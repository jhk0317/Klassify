import { execFile } from "child_process";

// A Finder-launched app gets a minimal PATH, without the places Docker Desktop and Homebrew put `docker`.
const TOOL_DIRS = ["/opt/homebrew/bin", "/usr/local/bin", "/Applications/Docker.app/Contents/Resources/bin"];

export function withToolPaths(path: string | undefined): string {
  const have = (path ?? "").split(":").filter(Boolean);
  return [...have, ...TOOL_DIRS.filter((d) => !have.includes(d))].join(":");
}

export function dockerStatus(): Promise<{ available: boolean; version?: string }> {
  return new Promise((resolve) => {
    execFile(
      "docker",
      ["version", "--format", "{{.Server.Version}}"],
      { timeout: 5000, env: { ...process.env, PATH: withToolPaths(process.env.PATH) } },
      (err, stdout) => {
        const version = stdout?.trim();
        resolve(err || !version ? { available: false } : { available: true, version });
      },
    );
  });
}
