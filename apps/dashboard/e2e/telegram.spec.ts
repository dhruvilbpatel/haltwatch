import { expect, test } from "@playwright/test";
import {
  clearBudgets,
  createApiKey,
  fakeMessages,
  fakeTap,
  fakeText,
  resetFake,
  signInToWorkspace,
  startSpender,
  TELEGRAM_CHAT as CHAT,
  type FakeMessage,
} from "./helpers";

// The second test relies on the chat the first one links.
test.describe.configure({ mode: "serial" });

test("an owner links Telegram with a one-time code", async ({ page }) => {
  await signInToWorkspace(page);
  await resetFake(page);
  await page.goto("/account");
  await expect(page.getByText("Connected as @haltwatch_test_bot")).toBeVisible({
    timeout: 20_000,
  });
  if (await page.getByText(/Linked as @tester/).isVisible()) {
    // approvals.spec.ts ran first and linked the chat: unlink so the full flow runs.
    await page.getByRole("button", { name: "Unlink", exact: true }).click();
    await page
      .getByRole("alertdialog")
      .getByRole("button", { name: "Unlink Telegram" })
      .click();
    await expect(page.getByText("Telegram unlinked")).toBeVisible();
  }
  await page.getByRole("button", { name: "Link Telegram" }).click();
  const code = (await page.locator("code").first().textContent())?.trim() ?? "";
  expect(code).toMatch(/^[0-9A-Z]{10}$/);
  await fakeText(page, CHAT, `/start ${code}`);
  await expect(page.getByText(/Linked as @tester/)).toBeVisible({
    timeout: 15_000,
  });
  await expect
    .poll(async () =>
      (await fakeMessages(page)).some((m) => m.text.startsWith("Linked to")),
    )
    .toBe(true);
});

test("a budget pause alerts on Telegram and Resume works from the button", async ({
  page,
  baseURL,
}) => {
  const ws = await signInToWorkspace(page);
  await clearBudgets(page, ws);
  await resetFake(page);
  const key = await createApiKey(page, ws);
  // A workspace-wide budget offers only Acknowledge, so the budget belongs to one agent: a
  // one-call run registers it first.
  const agent = `telegram-spender-${Date.now()}`;
  const first = startSpender(baseURL ?? "", key, [
    "--calls",
    "1",
    "--agent",
    agent,
  ]);
  try {
    expect(await first.exit).toBe(0);
  } finally {
    first.kill();
  }
  const list = (await (
    await page.request.get(`/api/workspaces/${ws}/agents`)
  ).json()) as {
    items: { id: string; name: string }[];
  };
  const agentId = list.items.find((a) => a.name === agent)?.id;
  expect(agentId).toBeTruthy();
  const created = await page.request.post(`/api/workspaces/${ws}/budgets`, {
    data: {
      agent_id: agentId,
      period: "day",
      limit: "0.01",
      action_on_exceed: "pause",
    },
  });
  expect(created.status()).toBe(201);
  const spender = startSpender(baseURL ?? "", key, [
    "--calls",
    "50",
    "--agent",
    agent,
  ]);
  try {
    let alert: FakeMessage | undefined;
    await expect
      .poll(
        async () => {
          alert = (await fakeMessages(page)).find((m) =>
            m.text.includes("Budget exceeded"),
          );
          return (
            alert?.reply_markup?.inline_keyboard[0]?.map((b) => b.text) ?? []
          );
        },
        { timeout: 45_000 },
      )
      .toEqual(["Resume", "Kill"]);
    // Raise the budget first, so the resume doesn't need a confirmation.
    const budgets = (await (
      await page.request.get(`/api/workspaces/${ws}/budgets`)
    ).json()) as { id: string }[];
    await page.request.patch(
      `/api/workspaces/${ws}/budgets/${budgets[0]?.id}`,
      { data: { limit: "1000" } },
    );
    const resume =
      alert?.reply_markup?.inline_keyboard[0]?.[0]?.callback_data ?? "";
    await fakeTap(page, CHAT, resume, alert?.message_id ?? 0);
    await expect
      .poll(
        async () =>
          (await fakeMessages(page)).find(
            (m) => m.message_id === alert?.message_id,
          )?.text ?? "",
        { timeout: 20_000 },
      )
      .toContain("from Telegram");
    expect(await spender.exit).toBe(0);
  } finally {
    spender.kill();
  }
});
