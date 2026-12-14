import { expect, test } from "@playwright/test";
import { createApiKey, signInToWorkspace, startDemoAgent } from "./helpers";

test.describe.configure({ mode: "serial" });

// Each attempt gets its own agent, so a retry never sees the previous attempt's state.
const agentName = (label: string, retry: number) => `looper-${label}-${Date.now()}-${retry}`;

test("a looping agent is paused, resumed by the owner, and paused again", async ({
  page,
  baseURL,
}, testInfo) => {
  test.setTimeout(120_000);
  const agent = agentName("loop", testInfo.retry);
  const ws = await signInToWorkspace(page);
  const key = await createApiKey(page, ws);

  const looper = startDemoAgent("looper.py", baseURL!, key, ["--agent", agent], 110_000);
  void looper.exit.catch(() => undefined); // it is killed below; only its output matters
  try {
    await page.goto(`/w/${ws}/incidents`);
    const loopLinks = page.getByRole("link", { name: /^Loop: search called \d+ times/ });
    await expect(loopLinks.first()).toBeVisible({ timeout: 45_000 });
    await loopLinks.first().click();
    await expect(page.getByRole("table", { name: "Repeated calls" })).toBeVisible();
    await page.getByRole("link", { name: `Go to ${agent}` }).click();
    await expect(page.getByText("Paused · loop")).toBeVisible();
    await expect(page.getByText("Paused: loop detected")).toBeVisible();

    await page.getByRole("button", { name: "Resume" }).click();
    await page.getByRole("button", { name: "Resume agent" }).click();

    // Counting restarts at the resume; the agent keeps looping, so a second incident opens.
    await page.goto(`/w/${ws}/incidents?status=all`);
    const mine = page.getByRole("row").filter({ hasText: agent });
    await expect(mine).toHaveCount(2, { timeout: 45_000 });
  } finally {
    looper.kill();
  }
});

test("an always-on agent that dies is flagged, then recovers", async ({
  page,
  baseURL,
}, testInfo) => {
  test.setTimeout(180_000);
  const agent = agentName("dead", testInfo.retry);
  const ws = await signInToWorkspace(page);
  const key = await createApiKey(page, ws);

  const first = startDemoAgent("looper.py", baseURL!, key, ["--agent", agent, "--forever"], 170_000);
  void first.exit.catch(() => undefined);
  let second: ReturnType<typeof startDemoAgent> | undefined;
  try {
    await page.goto(`/w/${ws}/agents`);
    await page.getByRole("link", { name: agent, exact: true }).click({ timeout: 30_000 });
    await page.getByRole("radio", { name: /Always on/ }).check();
    await page.getByLabel("Mark dead after (seconds)").fill("30");
    await page.getByRole("button", { name: "Save health settings" }).click();
    await expect(page.getByText("Healthy", { exact: true }).first()).toBeVisible({ timeout: 15_000 });

    first.kill(); // a crash: no clean shutdown, so no "stopped"
    // 30 s of silence plus up to one 30 s sweep, shown live without a reload.
    await expect(page.getByText("Dead", { exact: true }).first()).toBeVisible({ timeout: 90_000 });

    second = startDemoAgent("looper.py", baseURL!, key, ["--agent", agent, "--forever"], 60_000);
    void second.exit.catch(() => undefined);
    await expect(page.getByText("Healthy", { exact: true }).first()).toBeVisible({ timeout: 30_000 });

    await page.goto(`/w/${ws}/incidents?status=resolved`);
    await expect(
      page.getByRole("link", { name: `${agent} stopped sending check-ins` }),
    ).toBeVisible();
  } finally {
    first.kill();
    second?.kill();
  }
});
