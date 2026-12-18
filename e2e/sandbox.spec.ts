import { expect, test, type Page } from "@playwright/test";
import { launch, newExperimentWithModel, startFake, stopFake } from "./helpers";

// The sandbox states on a fake docker (engine/tests/fake_docker.py through launch()); no real Docker daemon is reached.
test.beforeAll(startFake);
test.afterAll(stopFake);

const NETWORK = "인터넷에 닿지 못해 만들지 못했습니다"; // ko.settings.imageFailed.network

const row = (page: Page, name: string) => page.locator("[data-row]").filter({ has: page.locator(".setting-name").getByText(name, { exact: true }) });
const dockerRow = (page: Page) => row(page, "상태"); // ko.settings.dockerStatus
const imageRow = (page: Page) => row(page, "샌드박스 이미지"); // ko.settings.image

async function modelReady(page: Page, model: string) {
  await newExperimentWithModel(page, model);
  await expect(page.getByRole("listitem").filter({ hasText: model })).toContainText("확인 통과 9/9", { timeout: 60_000 });
}

test("a stopped Docker: Settings says so and 2 세트 marks the runs that call execution tools unofficial", async () => {
  const { app, page } = await launch();
  try {
    await modelReady(page, "fake-good");
    await page.getByRole("link", { name: "2 세트" }).click();
    await expect(page.getByText("샌드박스가 없어 실행 도구를 부른 실행은 비공식으로 표시됩니다.")).toBeVisible();
    await expect(page.getByText("아직 없음")).toBeVisible();

    await page.getByRole("banner").getByRole("link", { name: "설정" }).click();
    await expect(dockerRow(page)).toContainText("Docker가 꺼져 있습니다", { timeout: 20_000 });
    await expect(dockerRow(page)).toContainText("Docker Desktop이나 Colima를 켜면 다시 확인합니다");
    await expect(imageRow(page)).toContainText("없음");
    await expect(imageRow(page).getByRole("button", { name: "지금 만들기" })).toBeDisabled();
  } finally {
    await app.close();
  }
});

test("Docker without images: 지금 만들기 fails on the network and says so", async () => {
  const { app, page } = await launch({ docker: "ready-no-images" });
  try {
    await page.getByRole("link", { name: "설정" }).click();
    await expect(dockerRow(page)).toContainText("감지됨 29.2.1", { timeout: 20_000 }); // the engine may still be starting
    await expect(imageRow(page)).toContainText("없음");
    await imageRow(page).getByRole("button", { name: "지금 만들기" }).click();
    await expect(imageRow(page)).toContainText("만드는 중 1/5 가짜 인터넷", { timeout: 10_000 }); // the fake builds 8 s
    await expect(imageRow(page)).toContainText(NETWORK, { timeout: 30_000 });
    await expect(imageRow(page).getByRole("button", { name: "지금 만들기" })).toBeEnabled();
  } finally {
    await app.close();
  }
});

test("Docker without images: 실행 시작 prepares, fails, and 샌드박스 없이 실행 runs UE unofficial", async () => {
  test.setTimeout(300_000);
  const { app, page } = await launch({ openrouterBase: true, docker: "ready-no-images" });
  try {
    await modelReady(page, "fake-good-shell");
    await page.evaluate(() => window.klass.setSecret("openrouter", "test-key"));

    await page.getByRole("link", { name: "2 세트" }).click();
    await expect(page.getByText("Docker 있음. 실행 시작 때 이미지를 먼저 만듭니다 (몇 분, 디스크 약 1.5 GB)")).toBeVisible();
    await expect(page.getByText(/샌드박스가 아직 없어/)).toHaveCount(0);
    await page.getByRole("button", { name: "일부만 돌리기" }).click();
    for (const code of ["EX", "DM", "SM", "JD"]) {
      await page.getByRole("checkbox", { name: new RegExp(`^${code} `) }).uncheck();
    }
    await expect(page.getByRole("checkbox", { name: /^UE / })).toBeChecked();
    await page.getByRole("button", { name: "실행 시작" }).click();

    await expect(page.getByRole("status").filter({ hasText: /^샌드박스 준비 중 1\/5 가짜 인터넷|^샌드박스를 켜는 중/ })).toBeVisible({ timeout: 10_000 });
    const failed = page.getByRole("status").filter({ hasText: `${NETWORK}. 샌드박스 없이 실행하면 실행 도구를 부른 실행은 비공식이 됩니다.` });
    await expect(failed).toBeVisible({ timeout: 30_000 });
    await expect(page.locator("a.c[title^='UE ']")).toHaveCount(0);
    await failed.getByRole("button", { name: "샌드박스 없이 실행" }).click();

    await expect(page.getByText("모두 끝났습니다")).toBeVisible({ timeout: 250_000 });
    await expect(failed).toHaveCount(0);
    const finished = page.locator("a.c[title^='UE ']");
    await expect(finished).toHaveCount(117);
    await expect(page.locator("[title^='JD ']")).toHaveCount(0);
    // fake-good-shell calls run_shell once in every UE arm (all 117 offer it); without a sandbox each call is unavailable
    await expect(page.getByText("샌드박스가 없어 실행 117개가 비공식입니다")).toBeVisible();

    const first = finished.first();
    await first.scrollIntoViewIfNeeded();
    await first.click();
    await expect(page.getByRole("heading", { level: 1 })).toHaveText(/^UE/);
    await expect(page.getByRole("note").filter({ hasText: "비공식 실행입니다. 실행 도구가 샌드박스 없이 '사용 불가'를 받았습니다." })).toBeVisible();
  } finally {
    await app.close();
  }
});
