import { expect, test } from "@playwright/test";
import {
  createApiKey,
  OWNER,
  runExampleAgent,
  signIn,
  signInToWorkspace,
  signOut,
  VIEWER,
} from "./helpers";

test("an agent's run shows up live and finishes with a cost", async ({
  page,
  baseURL,
}) => {
  const workspaceId = await signInToWorkspace(page);
  const key = await createApiKey(page, workspaceId);
  await page.goto(`/w/${workspaceId}/runs`);
  await expect(page.getByText("Live", { exact: true })).toBeVisible();
  await runExampleAgent(baseURL!, key);
  // No reload: the live stream makes the new runs appear.
  await expect(
    page.getByRole("cell", { name: "$0.000072" }).first(),
  ).toBeVisible({ timeout: 10_000 });
  await expect(
    page.getByRole("cell", { name: "plain-python-demo" }).first(),
  ).toBeVisible();
  await expect(
    page.getByRole("table").getByText("Succeeded").first(),
  ).toBeVisible();
});

test("the run timeline shows its spans and their details", async ({
  page,
  baseURL,
}) => {
  const workspaceId = await signInToWorkspace(page);
  await runExampleAgent(baseURL!, await createApiKey(page, workspaceId));
  await page.goto(`/w/${workspaceId}/runs`);
  await page.getByRole("table").getByRole("link").first().click();
  const timeline = page.getByRole("list", { name: "Span timeline" });
  await expect(timeline).toBeVisible();
  await expect(
    timeline.getByRole("button", { name: "chat gpt-4o-mini" }).first(),
  ).toBeVisible();
  await timeline
    .getByRole("button", { name: "execute_tool lookup_invoice" })
    .click();
  const panel = page.getByRole("dialog", {
    name: "execute_tool lookup_invoice",
  });
  await expect(panel.getByText("Input fingerprint")).toBeVisible();
  await expect(
    panel.getByText("lookup_invoice", { exact: true }).first(),
  ).toBeVisible();
});

test("a new API key is shown once", async ({ page }) => {
  const workspaceId = await signInToWorkspace(page);
  await page.goto(`/w/${workspaceId}/settings?tab=keys`);
  await page.getByRole("button", { name: "Create API key" }).click();
  const name = `once-${Date.now()}`;
  await page.getByLabel("Key name").fill(name);
  await page.getByRole("button", { name: "Create key" }).click();
  const secret = page.getByTestId("secret-value");
  await expect(secret).toHaveText(/^hwk_[a-z0-9]{8}_[A-Za-z0-9]{40}$/);
  const value = (await secret.textContent())!;
  await page.getByRole("button", { name: "Done" }).click();
  await expect(page.getByTestId("secret-value")).toHaveCount(0);
  await expect(page.getByRole("cell", { name, exact: true })).toBeVisible();
  await page.reload();
  await expect(page.getByText(value)).toHaveCount(0);
});

test("owners set price overrides; viewers can't change anything", async ({
  page,
}) => {
  const workspaceId = await signInToWorkspace(page);
  await page.goto(`/w/${workspaceId}/prices`);
  await page.getByRole("button", { name: "Add override" }).click();
  const dialog = page.getByRole("dialog", { name: "Add a price override" });
  await dialog.getByLabel("Provider", { exact: true }).fill("openai");
  await dialog.getByLabel("Model", { exact: true }).fill("e2e-model");
  await dialog
    .getByLabel("Input (USD per 1M tokens)", { exact: true })
    .fill("1.5");
  await dialog
    .getByLabel("Output (USD per 1M tokens)", { exact: true })
    .fill("2");
  await dialog.getByRole("button", { name: "Save override" }).click();
  await expect(dialog).toBeHidden();
  await page.getByLabel("Search models").fill("e2e-model");
  await expect(page.getByRole("cell", { name: /^e2e-model/ })).toBeVisible();

  await signOut(page);
  await signIn(page, VIEWER);
  await expect(page).toHaveURL(/\/agents$/);
  await page.goto(`/w/${workspaceId}/prices`);
  await expect(page.getByRole("table")).toBeVisible();
  await expect(page.getByRole("button", { name: "Add override" })).toHaveCount(
    0,
  );
  await page.goto(`/w/${workspaceId}/settings?tab=keys`);
  await expect(page.getByRole("table")).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Create API key" }),
  ).toHaveCount(0);
  await page.goto(`/w/${workspaceId}/settings`);
  await expect(page.getByLabel("Name", { exact: true })).toBeDisabled();
});

test("an override of the cache-write price is saved", async ({ page }) => {
  const workspaceId = await signInToWorkspace(page);
  await page.goto(`/w/${workspaceId}/prices`);
  await page.getByRole("button", { name: "Add override" }).click();
  const dialog = page.getByRole("dialog", { name: "Add a price override" });
  await dialog.getByLabel("Provider", { exact: true }).fill("anthropic");
  await dialog.getByLabel("Model", { exact: true }).fill("e2e-cache-write");
  await dialog.getByLabel("Input (USD per 1M tokens)", { exact: true }).fill("3");
  await dialog.getByLabel("Output (USD per 1M tokens)", { exact: true }).fill("15");
  await dialog.getByLabel("Cache write per M (USD)", { exact: true }).fill("3.75");
  await dialog.getByRole("button", { name: "Save override" }).click();
  await expect(dialog).toBeHidden();
  await page.getByLabel("Search models").fill("e2e-cache-write");
  const row = page.getByRole("row", { name: /e2e-cache-write/ });
  await expect(row).toBeVisible();
  await expect(row.getByRole("cell", { name: "$3.75", exact: true })).toBeVisible();
});

test("a new member must change the temporary password first", async ({
  page,
}) => {
  await signInToWorkspace(page);
  await page.goto("/org/members");
  await page.getByRole("button", { name: "Add person" }).click();
  const dialog = page.getByRole("dialog", { name: "Add a person" });
  const email = `member-${Date.now()}@e2e.example.com`;
  await dialog.getByLabel("Email", { exact: true }).fill(email);
  await dialog
    .getByLabel("Workspace", { exact: true })
    .selectOption({ label: "Main" });
  await dialog.getByRole("button", { name: "Add person" }).click();
  const secret = page.getByTestId("secret-value");
  await expect(secret).toBeVisible();
  const temporary = (await secret.textContent())!;
  await page.getByRole("button", { name: "Done" }).click();

  await signOut(page);
  await signIn(page, email, temporary);
  await expect(page).toHaveURL(/\/change-password$/);
  await page.getByLabel("Current password").fill(temporary);
  await page
    .getByLabel("New password", { exact: true })
    .fill("a brand new e2e password");
  await page
    .getByLabel("Confirm new password")
    .fill("a brand new e2e password");
  await page.getByRole("button", { name: "Change password" }).click();
  await expect(page).toHaveURL(/\/w\/[^/]+\/agents$/);
});

test("a deep link survives signing in", async ({ page }) => {
  const workspaceId = await signInToWorkspace(page);
  await signOut(page);
  await page.goto(`/w/${workspaceId}/costs?range=7`);
  await expect(page).toHaveURL(/\/login\?next=/);
  await signIn(page, OWNER);
  await expect(page).toHaveURL(new RegExp(`/w/${workspaceId}/costs`));
  await expect(page.getByRole("button", { name: "7 days" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
});

test("the agent page shows how the agent connects and its control limits", async ({
  page,
  baseURL,
}) => {
  const workspaceId = await signInToWorkspace(page);
  await runExampleAgent(baseURL!, await createApiKey(page, workspaceId));
  await page.goto(`/w/${workspaceId}/agents`);
  await page.getByRole("link", { name: "plain-python-demo" }).first().click();
  await expect(page.getByText(/^SDK · Plain Python/)).toBeVisible();
  const limits = page.getByRole("list", { name: "Control limits" });
  await expect(limits.getByText(/Model calls/)).toContainText("Checked before each call");
  await expect(limits.getByText(/Approvals/)).toContainText("Telegram and dashboard");
});
