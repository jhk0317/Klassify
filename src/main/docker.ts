import { homedir } from "os";

// A Finder-launched app gets a minimal PATH, without the places Docker Desktop and Homebrew put `docker`.
const TOOL_DIRS = ["/opt/homebrew/bin", "/usr/local/bin", "/Applications/Docker.app/Contents/Resources/bin"];

export function withToolPaths(path: string | undefined, home?: string): string {
  const have = (path ?? "").split(":").filter(Boolean);
  const dirs = [...TOOL_DIRS, `${home || homedir()}/.docker/bin`];
  return [...have, ...dirs.filter((d) => !have.includes(d))].join(":");
}
