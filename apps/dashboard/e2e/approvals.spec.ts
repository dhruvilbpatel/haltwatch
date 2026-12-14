import { expect, test } from "@playwright/test";
import {
  TELEGRAM_CHAT,
  createApiKey,
  ensureTelegramLinked,
  fakeMessages,
  fakeTap,
  resetFake,
  signInToWorkspace,
  startDemoAgent,
  type FakeMessage,
} from "./helpers";

test.describe.configure({ mode: "serial" });

const AGENT = `mailer-${Date.now()}`;

test("an owner approves an email from Telegram", async ({ page, baseURL }) => {
  const ws = await signInToWorkspace(page);
  await ensureTelegramLinked(page);
  await resetFake(page);
  const key = await createApiKey(page, ws);
  // A first run with no rules registers the agent and sends.
  const first = startDemoAgent("mailer.py", baseURL ?? "", key, [
    "--agent",
    AGENT,
  ]);
  try {
    expect(await first.exit).toBe(0);
  } finally {
    first.kill();
  }
  await page.goto(`/w/${ws}/agents`);
  await page.getByRole("link", { name: AGENT }).click();
  await page.getByRole("button", { name: "Add rule" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Tool").fill("send_email");
  await expect(dialog.getByText("Matches: send_email")).toBeVisible();
  await dialog.getByRole("button", { name: "Save rule" }).click();
  await expect(
    page.getByRole("table", { name: "Tool rules" }).getByText("send_email"),
  ).toBeVisible();

  const waiting = startDemoAgent("mailer.py", baseURL ?? "", key, [
    "--agent",
    AGENT,
  ]);
  try {
    let message: FakeMessage | undefined;
    await expect
      .poll(
        async () => {
          message = (await fakeMessages(page)).find((m) =>
            m.text.includes("Approval needed: send_email"),
          );
          return message !== undefined;
        },
        { timeout: 20_000 },
      )
      .toBe(true);
    expect(message!.text).toContain(
      "Email to client@acme.com: Invoice overdue",
    );
    const approve = message!.reply_markup!.inline_keyboard[0]!.find(
      (b) => b.text === "Approve",
    )!;
    await fakeTap(
      page,
      TELEGRAM_CHAT,
      approve.callback_data!,
      message!.message_id,
    );
    expect(await waiting.exit).toBe(0);
    expect(waiting.output()).toContain("sent to client@acme.com");
    await expect
      .poll(async () =>
        (await fakeMessages(page)).some(
          (m) =>
            m.message_id === message!.message_id &&
            m.text.includes("Approved by"),
        ),
      )
      .toBe(true);
  } finally {
    waiting.kill();
  }
});

test("an owner denies from the Approvals page with a reason", async ({
  page,
  baseURL,
}) => {
  const ws = await signInToWorkspace(page);
  const key = await createApiKey(page, ws);
  const waiting = startDemoAgent("mailer.py", baseURL ?? "", key, [
    "--agent",
    AGENT,
  ]);
  try {
    await page.goto(`/w/${ws}/approvals`);
    const row = page
      .getByRole("table", { name: "Pending approvals" })
      .getByRole("row")
      .filter({ hasText: "send_email" });
    await expect(row).toBeVisible({ timeout: 20_000 });
    await row.getByRole("button", { name: "Deny" }).click();
    const dialog = page.getByRole("dialog");
    await dialog.getByLabel("Reason (optional)").fill("wrong recipient");
    await dialog.getByRole("button", { name: "Deny tool call" }).click();
    expect(await waiting.exit).toBe(4);
    expect(waiting.output()).toContain("denied: Denied by");
    expect(waiting.output()).toContain("in the dashboard: wrong recipient");
    await page.getByRole("tab", { name: "History" }).click();
    await expect(
      page
        .getByRole("table", { name: "Approval history" })
        .getByText("Denied")
        .first(),
    ).toBeVisible();
  } finally {
    waiting.kill();
  }
});
