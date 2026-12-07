import { execFile } from "child_process";

export function dockerStatus(): Promise<{ available: boolean; version?: string }> {
  return new Promise((resolve) => {
    execFile("docker", ["version", "--format", "{{.Server.Version}}"], { timeout: 5000 }, (err, stdout) => {
      const version = stdout?.trim();
      resolve(err || !version ? { available: false } : { available: true, version });
    });
  });
}
