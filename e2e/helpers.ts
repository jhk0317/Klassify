import { _electron as electron, type ElectronApplication, type Page } from "@playwright/test";
import { spawn, type ChildProcess } from "child_process";
import { chmodSync, mkdtempSync, writeFileSync } from "fs";
import { tmpdir } from "os";
import { join } from "path";

export const ROOT = join(__dirname, "..");
let fake: ChildProcess | undefined;
export let fakeUrl = "";

export async function startFake() {
  const child = spawn("python3", ["-m", "tests.fake_openai_server", "--port", "0"], { cwd: join(ROOT, "engine"), stdio: ["ignore", "pipe", "inherit"] });
  fake = child;
  const port = await new Promise<number>((resolve, reject) => {
    child.stdout!.once("data", (c: Buffer) => resolve(JSON.parse(c.toString().split("\n")[0]).port));
    child.once("exit", (code) => reject(new Error(`fake server exited ${code}`)));
  });
  fakeUrl = `http://127.0.0.1:${port}/v1`;
}

export function stopFake() {
  fake?.kill();
}

export type FakeDocker = "stopped" | "ready-no-images";

const NO_REGISTRY = "#3 [internal] load metadata for docker.io/library/ubuntu:24.04\n" +
  "#3 ERROR: failed to do request: Head \"https://registry-1.docker.io/v2/library/ubuntu/manifests/24.04\": " +
  "dial tcp: lookup registry-1.docker.io: no such host\n";

/** The fake docker's state (engine/tests/fake_docker.py). "ready-no-images": the daemon answers and holds no image, and
 *  every build prints a registry lookup failure after a few seconds and exits 1. */
const DOCKER_STATES: Record<FakeDocker, object> = {
  stopped: { down: true },
  "ready-no-images": { images: {}, build_log: NO_REGISTRY, build_seconds: 8, build_exit: { "": 1 } },
};

/** Writes a fake `docker` into dir and returns its path. The state path is baked into the script as well, because the
 *  engine hands docker only PATH, HOME and DOCKER_* (sandbox_docker.docker_env). */
function installFakeDocker(dir: string, kind: FakeDocker): { docker: string; state: string } {
  const state = join(dir, "docker-state.json");
  writeFileSync(state, JSON.stringify(DOCKER_STATES[kind]));
  const docker = join(dir, "docker");
  const quote = (s: string) => `'${s.replace(/'/g, `'\\''`)}'`;
  writeFileSync(docker, `#!/bin/sh\nexport FAKE_DOCKER_STATE=${quote(state)}\nexec python3 ${quote(join(ROOT, "engine", "tests", "fake_docker.py"))} "$@"\n`);
  chmodSync(docker, 0o755);
  return { docker, state };
}

/** Starts the app with a temp data dir. `openrouterBase` points the model and judge calls at the fake server. The
 *  engine always gets a fake docker (default: its daemon is stopped), so no test reaches a real Docker daemon whatever
 *  the shell's Docker context; DOCKER_HOST points at no socket in case the fake were ever skipped. */
export async function launch(opts: { openrouterBase?: boolean; docker?: FakeDocker } = {}): Promise<{ app: ElectronApplication; page: Page }> {
  const root = mkdtempSync(join(tmpdir(), "klass-e2e-"));
  const docker = installFakeDocker(root, opts.docker ?? "stopped");
  const env: Record<string, string | undefined> = {
    ...process.env, KLASS_DATA_DIR: join(root, "data"), KLASS_PYTHON: "python3",
    KLASS_DOCKER: docker.docker, FAKE_DOCKER_STATE: docker.state, DOCKER_HOST: "unix:///nonexistent/klassify-e2e.sock",
  };
  delete env.ELECTRON_RENDERER_URL;
  delete env.DOCKER_CONTEXT;
  if (opts.openrouterBase) env.KLASS_OPENROUTER_BASE_URL = fakeUrl;
  const app = await electron.launch({ args: ["."], cwd: ROOT, env: env as Record<string, string> });
  const page = await app.firstWindow();
  return { app, page };
}

export async function newExperimentWithModel(page: Page, model: string) {
  await page.getByRole("button", { name: "새 실험" }).click();
  await page.getByLabel("실험 이름").fill("e2e 실험");
  await page.getByRole("button", { name: "만들기" }).click();
  await page.getByLabel("주소").fill(fakeUrl);
  await page.getByLabel("모델 이름").fill(model);
  await page.getByRole("button", { name: "확인하고 추가" }).click();
}
