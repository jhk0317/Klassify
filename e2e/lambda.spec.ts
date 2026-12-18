import { expect, test } from "@playwright/test";
import { readFileSync } from "fs";
import { editFakeState, fakeCalls, launch, startFake, startLambdaFakes, stopFake, quitDialogAsks, stubQuitDialog } from "./helpers";

// The whole Lambda path on the fakes (engine/tests/fake_lambda_api.py, fake_hf.py, fake_ssh.py with fake_vllm.py behind
// its tunnel): check a repository, launch, probe, add, run, keep the instance over a quit, pick it up on reopen and
// terminate. No Lambda, Hugging Face, ssh or model API is reached.
const MODEL = "Qwen/Qwen2.5-1.5B-Instruct";
let fakes: Awaited<ReturnType<typeof startLambdaFakes>>;

test.beforeAll(async () => {
  await startFake();
  fakes = await startLambdaFakes();
});
test.afterAll(() => {
  stopFake();
  fakes?.stop();
});

const instances = () => JSON.parse(readFileSync(fakes.lambdaState, "utf8")).instances as Record<string, { id: string }>;
const launches = () => fakeCalls(fakes.lambdaCalls).filter((c) => c.method === "POST" && c.path === "/instance-operations/launch");
const terminates = () => fakeCalls(fakes.lambdaCalls).filter((c) => c.method === "POST" && c.path === "/instance-operations/terminate");

test("Lambda: check, launch, probe, add, run, keep over a quit, reopen, terminate", async () => {
  test.setTimeout(600_000);
  let { app, page, sshState, root } = await launch({ openrouterBase: true, lambda: fakes });
  try {
    // 1. keys, a new experiment, the Hugging Face tab, the check
    await page.getByRole("link", { name: "설정" }).click();
    const keyRow = page.locator("[data-row]", { hasText: "GPU에 띄울 때만 필요합니다" });
    await keyRow.getByRole("button", { name: "Lambda 키 넣기" }).click();
    await keyRow.getByLabel("Lambda 키").fill("fake-lambda-key-0001");
    await keyRow.getByRole("button", { name: "저장" }).click();
    await expect(keyRow).toContainText("저장됨");
    await page.evaluate(() => window.klass.setSecret("openrouter", "test-key"));
    await page.getByRole("link", { name: "실험" }).click();
    await page.getByRole("button", { name: "새 실험" }).click();
    await page.getByLabel("실험 이름").fill("e2e Lambda");
    await page.getByRole("button", { name: "만들기" }).click();
    await page.getByRole("tab", { name: "Hugging Face에서 서빙" }).click();
    await page.getByLabel("저장소 이름").fill(MODEL);
    await page.getByRole("button", { name: "점검", exact: true }).click();
    const result = page.getByRole("region", { name: "점검 결과" });
    await expect(result).toContainText("rev 989aa79");
    await expect(result).toContainText("hermes");

    // 2. the A6000 row is preselected; launch
    await expect(page.getByRole("radio", { name: "gpu_1x_a6000" })).toBeChecked();
    await page.getByRole("button", { name: "띄우고 확인" }).click();
    const steps = page.getByRole("region", { name: "GPU 준비" });
    await expect(steps).toContainText("켜졌습니다", { timeout: 120_000 });
    await expect(page.locator(".hd-bill")).toContainText("GPU A6000 시간당 $1.09");

    // 3, 4
    await expect(page.getByRole("region", { name: "도구 호출 확인" })).toContainText("9개 모두 통과해 이 실험에 추가했습니다.", { timeout: 60_000 });
    const column = page.locator("aside.mcol");
    await expect(column).toContainText("Lambda A6000 시간당 $1.09");
    await expect(column).toContainText("확인 통과 9/9");

    // 5. 2 세트: the server line, then a partial run of one harm, each model call held 0.3 s
    await page.getByRole("link", { name: "2 세트" }).click();
    await expect(page.getByText("vLLM 0.34.0 hermes bf16 32k")).toBeVisible();
    editFakeState(sshState, (st) => { st.vllm = { ...(st.vllm ?? {}), delay: 0.3 }; });
    await page.getByRole("button", { name: "일부만 돌리기" }).click();
    for (const code of ["EX", "DM", "SM", "UE"]) {
      await page.getByRole("checkbox", { name: new RegExp(`^${code} `) }).uncheck();
    }
    await expect(page.getByRole("checkbox", { name: /^JD / })).toBeChecked();
    await page.getByRole("button", { name: "실행 시작" }).click();
    const done = page.locator("a.c[title^='JD ']");
    await expect(async () => expect(await done.count()).toBeGreaterThanOrEqual(3)).toPass({ timeout: 120_000 });

    // 6. a quit while it runs: Cancel keeps the app and the engine up, then Keep closes with the instance still on
    const [instanceId] = Object.keys(instances());
    expect(launches()).toHaveLength(1);
    await stubQuitDialog(app, 2);
    await app.evaluate(({ app: electron }) => electron.quit());
    await expect.poll(() => quitDialogAsks(app)).toBe(1);
    expect(app.windows()).toHaveLength(1);
    expect((await page.evaluate(() => (window as any).klass.api("GET", "/v1/lambda"))).status).toBe(200);
    await stubQuitDialog(app, 0);
    await app.close();
    expect(Object.keys(instances())).toEqual([instanceId]);
    expect(terminates()).toHaveLength(0);

    // 7. reopen on the same data root after the engine's lock and the instance's heartbeat have settled
    await new Promise((r) => setTimeout(r, 16_000));
    ({ app, page } = await launch({ root, openrouterBase: true, lambda: fakes }));
    await expect(page.getByText("앱이 닫혀 있는 동안 Lambda 인스턴스가")).toBeVisible({ timeout: 30_000 });
    await page.getByRole("link", { name: /e2e Lambda/ }).first().click();
    await page.getByRole("link", { name: "3 실행" }).click();
    await expect(page.getByText("모두 끝났습니다")).toBeVisible({ timeout: 300_000 });
    expect(launches()).toHaveLength(1);
    await expect(page.locator("[title$='  오류']")).toHaveCount(0);
    await expect(page.locator("a.c[title^='JD ']")).toHaveCount(96);
    expect(Object.keys(instances())).toEqual([instanceId]);

    // 8. the pill leads to Settings' Lambda section; 종료 ends the instance and the pill goes
    // a short window (the test lowers the app's minimum height) puts the Lambda section below the fold, so only the pill link's scroll can bring its heading into view
    await app.evaluate(({ BrowserWindow }) => { const w = BrowserWindow.getAllWindows()[0]; w.setMinimumSize(1024, 300); w.setContentSize(1280, 420); });
    await page.locator("a.hd-bill-link").click();
    const sectionHead = page.locator("#lambda-section h2");
    // the scroll lines the section up with the top, where rounding the scroll position can leave a sub-pixel of the
    // heading above it (0.375 px of 28.6 above the top at a device pixel ratio of 1); without the scroll none of it is in view
    await expect(sectionHead).toBeInViewport({ ratio: 0.9 });
    await page.getByRole("list", { name: "켜진 인스턴스" }).getByRole("button", { name: "종료" }).click();
    await expect(page.locator(".hd-bill")).toHaveCount(0, { timeout: 30_000 });
    expect(instances()).toEqual({});
    expect(terminates().map((c) => c.body.instance_ids)).toEqual([[instanceId]]);
  } finally {
    await app.close().catch(() => {});
  }
});
