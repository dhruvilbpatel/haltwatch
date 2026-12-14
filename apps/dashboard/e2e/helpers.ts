import { execFile, spawn, spawnSync } from "node:child_process";
import path from "node:path";
import { promisify } from "node:util";
import { expect, type Page } from "@playwright/test";

export const OWNER = "owner@e2e.example.com";
export const VIEWER = "viewer@e2e.example.com";
export const PASSWORD = "e2e password one"; // test-only; seeded by scripts/e2e_server.py
export const REPO_ROOT = path.resolve(import.meta.dirname, "../../..");

const run = promisify(execFile);

export async function signIn(
  page: Page,
  email: string,
  password = PASSWORD,
): Promise<void> {
  if (!page.url().includes("/login")) await page.goto("/login");
  await page.getByLabel("Email", { exact: true }).fill(email);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
}

export async function signInToWorkspace(
  page: Page,
  email = OWNER,
): Promise<string> {
  await signIn(page, email);
  await expect(page).toHaveURL(/\/w\/[^/]+\/agents$/);
  return workspaceIdFrom(page.url());
}

export async function signOut(page: Page): Promise<void> {
  await page.getByRole("button", { name: "Account menu" }).click();
  await page.getByRole("menuitem", { name: "Sign out" }).click();
  await expect(page).toHaveURL(/\/login/);
}

export function workspaceIdFrom(url: string): string {
  const match = /\/w\/([^/?]+)/.exec(url);
  if (!match?.[1]) throw new Error(`no workspace in ${url}`);
  return match[1];
}

export async function createApiKey(
  page: Page,
  workspaceId: string,
): Promise<string> {
  const response = await page.request.post(
    `/api/workspaces/${workspaceId}/api-keys`,
    {
      data: { name: `e2e-${Date.now()}` },
    },
  );
  expect(response.status()).toBe(201);
  const body = (await response.json()) as { key: string };
  return body.key;
}

/** Runs the plain-Python example agent (two runs, fake model) against the test server. */
export async function runExampleAgent(
  baseURL: string,
  apiKey: string,
): Promise<void> {
  await run(
    "uv",
    ["run", "python", "examples/demo-agents/plain_python/agent.py"],
    {
      cwd: REPO_ROOT,
      env: { ...process.env, HALTWATCH_URL: baseURL, HALTWATCH_API_KEY: apiKey },
      timeout: 60_000,
    },
  );
}

/** A spender agent started in the background; `kill()` stops its whole process group. */
export interface Spender {
  exit: Promise<number>;
  output: () => string;
  kill: () => void;
}

/**
 * Starts a demo agent script. `exit` resolves with its exit code, and rejects (after killing it)
 * if it doesn't exit within `timeoutMs` or can't be started. Always call `kill()` in a `finally`.
 */
export function startDemoAgent(
  script: string,
  baseURL: string,
  apiKey: string,
  args: string[],
  timeoutMs = 45_000,
): Spender {
  let output = "";
  const child = spawn(
    "uv",
    ["run", "python", `examples/demo-agents/plain_python/${script}`, ...args],
    {
      cwd: REPO_ROOT,
      env: { ...process.env, HALTWATCH_URL: baseURL, HALTWATCH_API_KEY: apiKey },
      detached: true, // own process group, so `uv` and its python child die together
    },
  );
  child.stdout.on("data", (chunk: Buffer) => (output += chunk.toString()));
  child.stderr.on("data", (chunk: Buffer) => (output += chunk.toString()));
  let done = false;
  const kill = () => {
    if (done || child.pid === undefined) return;
    try {
      if (process.platform === "win32") {
        // Windows has no process groups: kill the tree (uv and its python child) by pid.
        spawnSync("taskkill", ["/pid", String(child.pid), "/T", "/F"], { stdio: "ignore" });
      } else {
        process.kill(-child.pid, "SIGKILL");
      }
    } catch {
      // already gone
    }
  };
  const exit = new Promise<number>((resolve, reject) => {
    const timer = setTimeout(() => {
      kill();
      reject(
        new Error(`${script} did not exit within ${timeoutMs} ms:\n${output}`),
      );
    }, timeoutMs);
    child.on("error", (err) => {
      clearTimeout(timer);
      done = true;
      reject(new Error(`${script} failed to start: ${err.message}`));
    });
    child.on("exit", (code) => {
      clearTimeout(timer);
      done = true;
      resolve(code ?? -1);
    });
  });
  exit.catch(() => undefined); // a rejection is reported where the test awaits it
  return { exit, output: () => output, kill };
}

export function startSpender(
  baseURL: string,
  apiKey: string,
  args: string[],
  timeoutMs = 45_000,
): Spender {
  return startDemoAgent("spender.py", baseURL, apiKey, args, timeoutMs);
}

/** Deletes every budget in the workspace, so a test starts from a known state. */
export async function clearBudgets(
  page: Page,
  workspaceId: string,
): Promise<void> {
  const url = `/api/workspaces/${workspaceId}/budgets`;
  const list = await page.request.get(url);
  expect(list.status()).toBe(200);
  for (const b of (await list.json()) as { id: string }[]) {
    expect(
      (await page.request.delete(`${url}/${b.id}`, { data: {} })).status(),
    ).toBe(204);
  }
}

export const FAKE_TELEGRAM = `http://127.0.0.1:${process.env.FAKE_TELEGRAM_PORT ?? "8091"}`;

export interface FakeMessage {
  chat_id: string;
  message_id: number;
  text: string;
  reply_markup: {
    inline_keyboard: { text: string; callback_data?: string; url?: string }[][];
  } | null;
  disable_notification: boolean;
  reply_to: number | null;
}

export async function resetFake(page: Page): Promise<void> {
  expect((await page.request.post(`${FAKE_TELEGRAM}/_fake/reset`)).ok()).toBe(
    true,
  );
}

export async function fakeText(
  page: Page,
  chatId: number,
  text: string,
): Promise<void> {
  const response = await page.request.post(`${FAKE_TELEGRAM}/_fake/text`, {
    data: { chat_id: chatId, user_id: chatId, text },
  });
  expect(response.ok()).toBe(true);
}

export async function fakeTap(
  page: Page,
  chatId: number,
  data: string,
  messageId: number,
): Promise<void> {
  const response = await page.request.post(`${FAKE_TELEGRAM}/_fake/callback`, {
    data: { chat_id: chatId, user_id: chatId, data, message_id: messageId },
  });
  expect(response.ok()).toBe(true);
}

export async function fakeMessages(page: Page): Promise<FakeMessage[]> {
  const response = await page.request.get(`${FAKE_TELEGRAM}/_fake/messages`);
  expect(response.ok()).toBe(true);
  return (await response.json()) as FakeMessage[];
}

export const TELEGRAM_CHAT = 424242;

/** Link the owner's Telegram to the fake chat unless it is already linked (test files may
 * run in any order; telegram.spec.ts links the same chat). */
export async function ensureTelegramLinked(page: Page): Promise<void> {
  await page.goto("/account");
  await expect(page.getByText("Connected as @haltwatch_test_bot")).toBeVisible({
    timeout: 20_000,
  });
  if (await page.getByText(/Linked as @tester/).isVisible()) return;
  await page.getByRole("button", { name: "Link Telegram" }).click();
  const code = (await page.locator("code").first().textContent())?.trim() ?? "";
  await fakeText(page, TELEGRAM_CHAT, `/start ${code}`);
  await expect(page.getByText(/Linked as @tester/)).toBeVisible({
    timeout: 15_000,
  });
}
