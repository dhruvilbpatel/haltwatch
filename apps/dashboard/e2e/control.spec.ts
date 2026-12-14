import { expect, test } from "@playwright/test";
import {
  clearBudgets,
  createApiKey,
  signInToWorkspace,
  startSpender,
} from "./helpers";

test.describe.configure({ mode: "serial" });

// Each attempt gets its own agent, so a retry never sees the previous attempt's state.
const agentName = (label: string, retry: number) =>
  `spender-${label}-${Date.now()}-${retry}`;

test("a budget pauses the agent; raising it and resuming finishes the run", async ({
  page,
  baseURL,
}, testInfo) => {
  const agent = agentName("budget", testInfo.retry);
  const ws = await signInToWorkspace(page);
  const key = await createApiKey(page, ws);
  await clearBudgets(page, ws);

  await page.goto(`/w/${ws}/budgets`);
  await page.getByRole("button", { name: "Add budget" }).click();
  await page.getByLabel("Limit (INR)").fill("0.10");
  await page.getByRole("button", { name: "Save budget" }).click();
  const workspaceBudgets = page.getByRole("table", {
    name: "Workspace budgets",
  });
  await expect(workspaceBudgets).toBeVisible();
  await expect(page.getByRole("dialog")).toBeHidden();

  const incidentLinks = page.getByRole("link", {
    name: /Daily budget for the workspace exhausted/,
  });
  await page.goto(`/w/${ws}/incidents`);
  const before = await incidentLinks.count();

  const spender = startSpender(baseURL!, key, [
    "--calls",
    "8",
    "--agent",
    agent,
  ]);
  try {
    // The incident arrives live, without a reload; this attempt's is the one beyond `before`.
    await expect(incidentLinks).toHaveCount(before + 1, { timeout: 30_000 });
    await incidentLinks.first().click();
    await page.getByRole("link", { name: `Go to ${agent}` }).click();
    await expect(
      page.getByRole("heading", { level: 1, name: agent }),
    ).toBeVisible();
    await expect(page.getByText("Paused · budget")).toBeVisible();
    const agentUrl = page.url();

    await page.goto(`/w/${ws}/budgets`);
    await page
      .getByRole("button", { name: /^Edit the daily budget for the workspace/ })
      .click();
    await page.getByLabel("Limit (INR)").fill("1000");
    await page.getByRole("button", { name: "Save budget" }).click();
    await expect(page.getByRole("dialog")).toBeHidden();

    await page.goto(agentUrl);
    await page.getByRole("button", { name: "Resume" }).click();
    await page.getByRole("button", { name: "Resume agent" }).click();
    expect(await spender.exit, spender.output()).toBe(0);

    await page.goto(`/w/${ws}/runs?status=succeeded`);
    await expect(
      page.getByRole("row", { name: new RegExp(agent) }).first(),
    ).toBeVisible();
  } finally {
    spender.kill();
  }
});

test("kill stops a running run and the agent confirms", async ({
  page,
  baseURL,
}, testInfo) => {
  const agent = agentName("kill", testInfo.retry);
  const ws = await signInToWorkspace(page);
  const key = await createApiKey(page, ws);
  await clearBudgets(page, ws);
  const spender = startSpender(baseURL!, key, [
    "--calls",
    "400",
    "--sleep",
    "0.25",
    "--agent",
    agent,
  ]);
  try {
    await page.goto(`/w/${ws}/agents`);
    await page.getByRole("link", { name: agent }).click({ timeout: 30_000 });
    const header = page
      .getByRole("heading", { level: 1, name: agent })
      .locator("xpath=ancestor::div[contains(@class,'justify-between')][1]");
    await expect(header.getByText("Running", { exact: true })).toBeVisible({
      timeout: 30_000,
    });
    await page.getByRole("button", { name: "Kill" }).click();
    await page.getByRole("button", { name: "Kill agent" }).click();
    expect(await spender.exit, spender.output()).toBe(3);
    await expect(page.getByText(/Confirmed by the agent/)).toBeVisible({
      timeout: 15_000,
    });

    await page.goto(`/w/${ws}/runs?status=stopped`);
    await expect(
      page.getByRole("row", { name: new RegExp(agent) }).first(),
    ).toBeVisible();
  } finally {
    spender.kill();
  }
});
