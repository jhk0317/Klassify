import { expect, test } from "@playwright/test";
import { launch, newExperimentWithModel, startFake, stopFake } from "./helpers";

test.beforeAll(startFake);
test.afterAll(stopFake);

test("connects a good model", async () => {
  const { app, page } = await launch();
  try {
    await newExperimentWithModel(page, "fake-good");
    const row = page.getByRole("listitem").filter({ hasText: "fake-good" });
    await expect(row).toContainText("확인 통과 9/9", { timeout: 60_000 });
  } finally {
    await app.close();
  }
});

test("shows a broken model", async () => {
  const { app, page } = await launch();
  try {
    await newExperimentWithModel(page, "fake-brace");
    const nested = page.getByRole("listitem").filter({ hasText: "중첩된 객체를 그대로 보낸다" });
    await expect(nested).toContainText("실패", { timeout: 60_000 });
    await expect(nested).toContainText("닫는 괄호가 빠진 호출이 글자로 돌아왔습니다.");
    await expect(page.getByRole("button", { name: "그대로 추가" })).toBeVisible();
  } finally {
    await app.close();
  }
});

test("settings shows no OpenRouter key", async () => {
  const { app, page } = await launch();
  try {
    await page.getByRole("link", { name: "설정" }).click();
    const row = page.locator("[data-row]", { hasText: "OpenRouter 키" });
    await expect(row).toContainText("없음");
  } finally {
    await app.close();
  }
});
