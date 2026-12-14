import { expect, test, type Locator, type Page } from "@playwright/test";
import { agentId, newest, signInToDemo } from "./demo-helpers";

/**
 * The target "dashboard pages load in < 1 s": one navigation timing per page,
 * after the history seed. Each is a full page load (page.goto) until the page's content is
 * visible, recorded as a "timing" annotation (page, ms) that test_nfr.py reads from the JSON
 * report. Run only with --grep @timing, after scripts/acceptance/seed_history.py.
 */
test("@timing one navigation per dashboard page", async ({ page }) => {
  const ws = await signInToDemo(page);
  const looper = await agentId(page, ws, "looper");
  const run = await newest(page, ws, "runs", { agent_id: looper });
  const incident = await newest(page, ws, "incidents", { agent_id: looper });
  const pages: [string, string, (p: Page) => Locator][] = [
    ["agents", `/w/${ws}/agents`, (p) => p.getByRole("link", { name: "history-01", exact: true })],
    ["agent", `/w/${ws}/agents/${looper}`, (p) => p.getByRole("heading", { level: 1, name: "looper" })],
    ["runs", `/w/${ws}/runs`, (p) => p.getByRole("table").getByRole("link").first()],
    ["run", `/w/${ws}/runs/${run}`, (p) => p.getByRole("list", { name: "Span timeline" })],
    ["costs", `/w/${ws}/costs`, (p) => p.getByRole("row", { name: /history-01/ })],
    ["incidents", `/w/${ws}/incidents`, (p) => p.getByRole("table").getByRole("link").first()],
    ["incident", `/w/${ws}/incidents/${incident}`, (p) => p.getByRole("heading", { level: 1 })],
  ];
  await page.goto(`/w/${ws}/agents`); // the bundle is cached from here on, as for a user
  await expect(pages[0][2](page)).toBeVisible({ timeout: 30_000 });
  for (const [name, url, ready] of pages) {
    const started = Date.now();
    await page.goto(url);
    await expect(ready(page)).toBeVisible({ timeout: 30_000 });
    const ms = Date.now() - started;
    test.info().annotations.push({ type: "timing", description: JSON.stringify({ page: name, ms }) });
  }
});
