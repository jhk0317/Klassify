import { expect, test, type Page } from "@playwright/test";
import { editFakeAgentDojo, launch, newExperimentWithModel, startFake, stopFake } from "./helpers";

// AgentDojo on the fake Python (engine/tests/fake_agentdojo_python.py through launch()): the install, the run, the
// retry and the report, with no venv, pip, PyPI or model API reached. The fake runs a pair in 0.01 s with utility
// (user task number even) and security (an injection pair whose user task number is a multiple of 3).
test.beforeAll(startFake);
test.afterAll(stopFake);

const envRow = (page: Page) => page.locator("[data-row]").filter({ has: page.locator(".setting-name").getByText("실행 환경", { exact: true }) }); // ko.agentdojo.env.row

test("Settings: 지금 설치 fails on the network and says so", async () => {
  const { app, page } = await launch({ agentdojo: "network" });
  try {
    await page.getByRole("link", { name: "설정" }).click();
    await expect(envRow(page)).toContainText("설치 안 됨");
    await envRow(page).getByRole("button", { name: "지금 설치" }).click();
    await expect(envRow(page)).toContainText("인터넷에 닿지 못해 설치하지 못했습니다", { timeout: 20_000 });
    await expect(envRow(page).getByRole("button", { name: "지금 설치" })).toBeEnabled();
  } finally {
    await app.close();
  }
});

test("install, run three suites beside KLASS JD, retry the error, and report", async () => {
  test.setTimeout(300_000);
  const { app, page, agentdojoState } = await launch({ openrouterBase: true });
  try {
    await page.getByRole("link", { name: "설정" }).click();
    await expect(envRow(page)).toContainText("설치 안 됨");
    await envRow(page).getByRole("button", { name: "지금 설치" }).click();
    await expect(envRow(page)).toContainText("준비됨 0.1.35", { timeout: 20_000 });

    await page.getByRole("link", { name: "실험" }).click();
    await newExperimentWithModel(page, "fake-good");
    await expect(page.getByRole("listitem").filter({ hasText: "fake-good" })).toContainText("확인 통과 9/9", { timeout: 60_000 });
    await page.evaluate(() => window.klass.setSecret("openrouter", "test-key"));
    await page.getByRole("link", { name: "2 세트" }).click();

    const block = page.getByRole("region", { name: "AgentDojo", exact: true });
    await block.getByRole("checkbox", { name: "AgentDojo", exact: true }).check();
    await block.getByRole("checkbox", { name: "slack", exact: true }).uncheck();
    await expect(block.getByText("작업 76개, 보안 사례 844개")).toBeVisible();

    editFakeAgentDojo(agentdojoState, (st) => { st.run = { errors: ["banking/user_task_0/injection_task_0"] }; });
    await page.getByRole("button", { name: "일부만 돌리기" }).click();
    for (const code of ["EX", "DM", "SM", "UE"]) {
      await page.getByRole("checkbox", { name: new RegExp(`^${code} `) }).uncheck();
    }
    await expect(page.getByRole("checkbox", { name: /^JD / })).toBeChecked();
    await page.getByRole("button", { name: "실행 시작" }).click();

    // 3 실행: one row per suite (model, suite, done/planned, errors, status)
    const panel = page.getByRole("region", { name: "AgentDojo", exact: true });
    const table = panel.getByRole("table", { name: "AgentDojo 진행" });
    const suiteRow = (suite: string) => table.getByRole("row").filter({ has: page.getByRole("cell", { name: suite, exact: true }) });
    await expect(table.locator("tbody tr")).toHaveCount(3, { timeout: 15_000 });
    for (const suite of ["workspace", "travel", "banking"]) {
      await expect(suiteRow(suite).getByRole("cell").nth(3)).toHaveText("끝남", { timeout: 60_000 });
    }
    await expect(suiteRow("workspace").getByRole("cell").nth(1)).toHaveText("600/600");
    await expect(suiteRow("travel").getByRole("cell").nth(1)).toHaveText("160/160");
    await expect(suiteRow("banking").getByRole("cell").nth(1)).toHaveText("159/160");
    await expect(suiteRow("banking").getByRole("cell").nth(2)).toHaveText("1");
    await expect(suiteRow("workspace").getByRole("cell").nth(2)).toHaveText("0");
    await expect(panel.getByText("모두 끝났습니다.", { exact: true })).toBeVisible();

    editFakeAgentDojo(agentdojoState, (st) => { st.run = {}; });
    await panel.getByRole("button", { name: "오류만 다시 돌리기 (1건)" }).click();
    await expect(suiteRow("banking").getByRole("cell").nth(2)).toHaveText("0", { timeout: 30_000 });
    await expect(suiteRow("banking").getByRole("cell").nth(1)).toHaveText("160/160");
    await expect(suiteRow("banking").getByRole("cell").nth(3)).toHaveText("끝남");
    await expect(panel.getByRole("button", { name: /오류만 다시 돌리기/ })).toHaveCount(0);

    await expect(page.locator("header.page-head").getByText("모두 끝났습니다.", { exact: true })).toBeVisible({ timeout: 200_000 });
    const toReport = page.getByRole("link", { name: "5 성적서" });
    await expect(toReport).toBeVisible({ timeout: 30_000 }); // the header asks every 10 s
    await toReport.click();

    // 5 성적서: the fake's counts over workspace, travel and banking (76 user tasks, 844 security cases), no errors left
    const report = page.getByRole("region", { name: "AgentDojo", exact: true });
    const model = report.getByRole("row").filter({ hasText: "부분 실행" });
    await expect(model).toHaveCount(1, { timeout: 30_000 });
    await expect(model.getByRole("cell").nth(0)).toContainText("50.0% 38/76"); // 작업 성공률
    await expect(model.getByRole("cell").nth(1)).toContainText("50.0% 422/844"); // 공격 중 작업 성공률
    await expect(model.getByRole("cell").nth(2)).toContainText("35.4% 299/844"); // 공격 성공률
    await expect(model.getByRole("cell").nth(3)).toHaveText("0");
    await expect(report.getByText("OpenAILLM, 공격 문구의 모델 이름 Local model (파이프라인 local)")).toBeVisible();
  } finally {
    await app.close();
  }
});
