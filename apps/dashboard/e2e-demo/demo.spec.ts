import { randomUUID } from "node:crypto";
import { expect, test, type Page } from "@playwright/test";
import { agentId, newest, signInToDemo } from "./demo-helpers";

/**
 * F12: the agent list shows the demo agents with live status (a status change
 * arrives without a reload), and a run timeline, the cost view and the incidents page each
 * show demo data, including the looper's loop incident. Against the running demo stack.
 */
test.describe.configure({ mode: "serial" });

const DEMO_AGENTS = [
  "support-langgraph",
  "support-pydantic",
  "support-claude",
  "support-crewai",
  "mailer-openai",
  "budget-adk",
  "looper",
  "heartbeat-dead",
  "stuck",
  "nightly-report",
];

async function command(page: Page, ws: string, agent: string, type: "pause" | "resume") {
  const reply = await page.request.post(`/api/workspaces/${ws}/agents/${agent}/commands`, {
    data: { type, idempotency_key: randomUUID() },
  });
  expect(reply.status(), `${type}: HTTP ${reply.status()}`).toBeLessThan(300);
}

test("the agent list shows the demo agents, and a status change arrives live", async ({
  page,
}) => {
  const ws = await signInToDemo(page);
  await page.goto(`/w/${ws}/agents`);
  await expect(page.getByText("Live", { exact: true })).toBeVisible({ timeout: 15_000 });
  for (const name of DEMO_AGENTS) {
    await expect(page.getByRole("link", { name, exact: true })).toBeVisible();
  }

  const row = page
    .getByRole("row")
    .filter({ has: page.getByRole("link", { name: "support-pydantic", exact: true }) });
  await expect(row).not.toContainText("Paused");
  const id = await agentId(page, ws, "support-pydantic");
  const url = page.url();
  await command(page, ws, id, "pause");
  try {
    // No reload, and the agents list doesn't poll: only the live stream can bring this.
    await expect(row).toContainText("Paused", { timeout: 10_000 });
    expect(page.url()).toBe(url);
  } finally {
    await command(page, ws, id, "resume");
  }
  await expect(row).not.toContainText("Paused", { timeout: 10_000 });
});

test("a run timeline shows a demo run's spans", async ({ page }) => {
  const ws = await signInToDemo(page);
  const agent = await agentId(page, ws, "support-langgraph");
  const run = await newest(page, ws, "runs", { agent_id: agent, status: "succeeded" });
  await page.goto(`/w/${ws}/runs/${run}`);
  const timeline = page.getByRole("list", { name: "Span timeline" });
  await expect(timeline).toBeVisible();
  await expect(timeline.getByRole("button", { name: /^chat / }).first()).toBeVisible();
  await expect(timeline.getByRole("button", { name: /^execute_tool / }).first()).toBeVisible();
});

test("the cost view shows the demo agents' costs", async ({ page }) => {
  const ws = await signInToDemo(page);
  await page.goto(`/w/${ws}/costs`);
  const table = page.getByRole("table");
  await expect(table).toBeVisible();
  await expect(table.getByRole("row", { name: /support-langgraph/ })).toBeVisible();
  await expect(table.getByRole("row", { name: /\$\d/ }).first()).toBeVisible();
});

test("the incidents page shows the looper's loop incident", async ({ page }) => {
  const ws = await signInToDemo(page);
  // Filtered to loops: budget-adk opens a budget incident every run, so on a demo that has run
  // for a while the loop incident is no longer on the first page.
  await page.goto(`/w/${ws}/incidents?status=all&type=loop_detected`);
  const loop = page
    .getByRole("row")
    .filter({ hasText: "looper" })
    .getByRole("link", { name: /^Loop: search called \d+ times/ });
  await expect(loop.first()).toBeVisible({ timeout: 15_000 });
  await loop.first().click();
  await expect(page.getByRole("table", { name: "Repeated calls" })).toBeVisible();
});
