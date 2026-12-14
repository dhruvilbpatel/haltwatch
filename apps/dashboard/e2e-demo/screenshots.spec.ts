import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test, type Page } from "@playwright/test";
import { agentId, signInToDemo } from "./demo-helpers";

/**
 * The README's screenshots, taken from a fresh demo stack:
 *   DEMO_SCREENSHOTS=1 DEMO_URL=http://127.0.0.1:8180 DEMO_LOGIN_FILE=../../deploy/demo/demo-login.txt \
 *     npx playwright test -c playwright.demo.config.ts screenshots.spec.ts
 * Writes assets/readme/{agents,run-budget-stop,approval}.png at 1440×900. Skipped unless
 * DEMO_SCREENSHOTS=1, so the acceptance run's dashboard checks never rewrite them.
 */
test.skip(process.env.DEMO_SCREENSHOTS !== "1", "set DEMO_SCREENSHOTS=1 to take the README screenshots");
test.describe.configure({ mode: "serial" });
test.use({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1, colorScheme: "light" });

const OUT = resolve(dirname(fileURLToPath(import.meta.url)), "../../../assets/readme");

async function shoot(page: Page, name: string) {
  mkdirSync(OUT, { recursive: true });
  await page.waitForLoadState("networkidle");
  await page.screenshot({ path: resolve(OUT, `${name}.png`) });
}

interface Item {
  id: string;
}

/** Polls a dashboard list until it has an item, for up to `ms`; returns the newest. */
async function waitForFirst(page: Page, url: string, ms: number): Promise<string> {
  let id: string | undefined;
  await expect
    .poll(
      async () => {
        const reply = await page.request.get(url);
        id = ((await reply.json()) as { items: Item[] }).items[0]?.id;
        return id;
      },
      { timeout: ms, intervals: [2_000] },
    )
    .toBeTruthy();
  return id as string;
}

test("the agents list", async ({ page }) => {
  const ws = await signInToDemo(page);
  await page.goto(`/w/${ws}/agents`);
  await expect(page.getByText("Live", { exact: true })).toBeVisible({ timeout: 15_000 });
  await expect(page.getByRole("link", { name: "looper", exact: true })).toBeVisible();
  await shoot(page, "agents");
});

test("a run stopped by its budget", async ({ page }) => {
  const ws = await signInToDemo(page);
  const agent = await agentId(page, ws, "budget-adk");
  const run = await waitForFirst(
    page,
    `/api/workspaces/${ws}/runs?limit=1&agent_id=${agent}&status=stopped`,
    60_000,
  );
  await page.goto(`/w/${ws}/runs/${run}`);
  await expect(page.getByRole("list", { name: "Span timeline" })).toBeVisible();
  await shoot(page, "run-budget-stop");
});

test("an approval waiting for an answer", async ({ page }) => {
  test.setTimeout(300_000);
  const ws = await signInToDemo(page);
  const agent = await agentId(page, ws, "mailer-openai");
  // The mailer asks every 3 minutes and its request expires after 2, so wait for the next one.
  const approval = await waitForFirst(
    page,
    `/api/workspaces/${ws}/approvals?limit=1&status=pending&agent_id=${agent}`,
    240_000,
  );
  await page.goto(`/w/${ws}/approvals/${approval}`);
  await expect(page.getByRole("button", { name: "Approve" })).toBeVisible();
  await shoot(page, "approval");
});
