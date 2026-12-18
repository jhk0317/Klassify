import { _electron as electron, expect, test, type ElectronApplication, type Page } from "@playwright/test";
import { execFileSync } from "child_process";
import { existsSync, mkdtempSync, rmSync, statSync } from "fs";
import { tmpdir } from "os";
import { join } from "path";
import { mountDmg, type MountedDmg } from "./dmg";

type Api = { status: number; json: any };
type EngineState = { state: string; detail?: string; kind?: string };

let dmg: MountedDmg;

const escapeRegExp = (t: string) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

test.beforeAll(() => {
  const path = process.env.KLASS_DMG;
  if (!path) throw new Error("set KLASS_DMG=<path to the dmg>");
  dmg = mountDmg(path);
});

test.afterAll(() => {
  dmg?.detach();
});

/** The packaged app gets only this env. KLASS_PYTHON and KLASS_SEED_PATH are traps it must ignore. */
function launch(dataDir: string, exe: string = dmg.exe, extraEnv: Record<string, string> = {}): Promise<ElectronApplication> {
  return electron.launch({
    executablePath: exe,
    args: [],
    env: {
      HOME: process.env.HOME ?? "",
      TMPDIR: process.env.TMPDIR ?? tmpdir(),
      KLASS_DATA_DIR: dataDir,
      PATH: "/usr/bin:/bin:/usr/sbin:/sbin",
      KLASS_PYTHON: "/usr/bin/false",
      KLASS_SEED_PATH: "/nonexistent",
      // A packaged app drops KLASS_DOCKER, so no fake: the real docker it finds must reach no daemon (not HOME's context).
      DOCKER_HOST: "unix:///nonexistent/klassify-e2e.sock",
      ...extraEnv,
    },
  });
}

async function untilReady(page: Page) {
  await expect
    .poll(async () => (await page.evaluate(() => (window as any).klass.getEngineState())) as EngineState, { timeout: 60_000, intervals: [500] })
    .toMatchObject({ state: "ready" });
}

const call = (page: Page, path: string) => page.evaluate((p) => (window as any).klass.api("GET", p), path) as Promise<Api>;

test("the packaged app starts its own Python and opens the set", async () => {
  const dataDir = join(mkdtempSync(join(tmpdir(), "klass-pk-")), "data");
  const app = await launch(dataDir);
  try {
    const page = await app.firstWindow();
    await untilReady(page);
    const health = await call(page, "/v1/health");
    expect(health.json.python_path).toMatch(new RegExp("^" + escapeRegExp(`${dmg.resources}/python/`)));
    expect(health.json.python).toMatch(/^3\.12\./);
    const set = await call(page, "/v1/sets/current");
    expect(set.json.cases).toBe(757);
    expect(set.json.arms.attack).toBe(299);
    expect(existsSync(join(dataDir, "bench.db"))).toBe(true);
  } finally {
    await app.close();
  }
});

test("running the app leaves its signature valid", async () => {
  // a read-only dmg cannot show a changed bundle, so run a copy out of it and verify that copy afterwards
  const work = mkdtempSync(join(tmpdir(), "klass-copy-"));
  const copy = join(work, "Klassify.app");
  try {
    execFileSync("/usr/bin/ditto", [dmg.app, copy]);
    const app = await launch(join(work, "data"), join(copy, "Contents", "MacOS", "Klassify"));
    try {
      await untilReady(await app.firstWindow());
    } finally {
      await app.close();
    }
    execFileSync("/usr/bin/codesign", ["--verify", "--deep", "--strict", copy], { stdio: "pipe" });
  } finally {
    rmSync(work, { recursive: true, force: true });
  }
});

test("a second launch keeps the data folder", async () => {
  const dataDir = join(mkdtempSync(join(tmpdir(), "klass-pk-")), "data");
  let app = await launch(dataDir);
  try {
    await untilReady(await app.firstWindow());
  } finally {
    await app.close();
  }
  const ino = statSync(join(dataDir, "bench.db")).ino;
  app = await launch(dataDir);
  try {
    await untilReady(await app.firstWindow());
    expect(statSync(join(dataDir, "bench.db")).ino).toBe(ino);
  } finally {
    await app.close();
  }
});

test("the bundled Python reaches HTTPS with certifi", () => {
  const py = `${dmg.resources}/python/bin/python3`;
  const eng = `${dmg.resources}/engine`;
  const out = execFileSync(
    py,
    [
      "-I",
      "-c",
      "import certifi, ssl, urllib.request; urllib.request.urlopen('https://openrouter.ai/api/v1/models', context=ssl.create_default_context(cafile=certifi.where()), timeout=30).read(64); print('ok')",
    ],
    { encoding: "utf8", env: { PATH: "/usr/bin:/bin" } },
  );
  expect(out.trim()).toBe("ok");
  execFileSync(py, ["-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import bench.providers", eng], { env: { PATH: "/usr/bin:/bin" } });
});

test("the packaged app ignores the Lambda test hooks", async () => {
  const dataDir = join(mkdtempSync(join(tmpdir(), "klass-pk-")), "data");
  // Traps on closed ports: a packaged app that honoured them would fail to reach them, and the answers below would differ.
  const app = await launch(dataDir, dmg.exe, {
    KLASS_LAMBDA_BASE_URL: "http://127.0.0.1:9/trap",
    KLASS_HF_BASE_URL: "http://127.0.0.1:9/trap",
    KLASS_SSH: "/usr/bin/false",
  });
  try {
    const page = await app.firstWindow();
    await untilReady(page);
    const lambda = await call(page, "/v1/lambda");
    expect(lambda.status).toBe(200);
    expect(lambda.json.api).toBe("https://cloud.lambda.com/api/v1");
    expect(lambda.json.ssh).toBe("/usr/bin/ssh");
    expect(lambda.json.lambda).toBe("no_key");
    // With no key the Hugging Face tab asks for one and makes no call.
    await page.getByRole("button", { name: "새 실험" }).click();
    await page.getByLabel("실험 이름").fill("packaged Lambda");
    await page.getByRole("button", { name: "만들기" }).click();
    await page.getByRole("tab", { name: "Hugging Face에서 서빙" }).click();
    await expect(page.getByText("Lambda 키가 없어 지금은 쓸 수 없습니다.")).toBeVisible();
  } finally {
    await app.close();
  }
});
