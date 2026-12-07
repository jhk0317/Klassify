import { _electron as electron, type ElectronApplication, type Page } from "@playwright/test";
import { spawn, type ChildProcess } from "child_process";
import { mkdtempSync } from "fs";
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

/** Starts the app with a temp data dir. `openrouterBase` points the model and judge calls at the fake server. */
export async function launch(opts: { openrouterBase?: boolean } = {}): Promise<{ app: ElectronApplication; page: Page }> {
  const env: Record<string, string | undefined> = { ...process.env, KLASS_DATA_DIR: join(mkdtempSync(join(tmpdir(), "klass-e2e-")), "data"), KLASS_PYTHON: "python3" };
  delete env.ELECTRON_RENDERER_URL;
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
