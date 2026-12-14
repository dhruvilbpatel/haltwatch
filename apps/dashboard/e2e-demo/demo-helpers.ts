import { readFileSync } from "node:fs";
import { expect, type Page } from "@playwright/test";

/** The demo owner's email and password, from the login file `./demo.sh up` writes. Read
 * here and typed into the sign-in form; never printed, logged or attached. */
function demoLogin(): { email: string; password: string } {
  const path = process.env.DEMO_LOGIN_FILE;
  if (!path) throw new Error("set DEMO_LOGIN_FILE to the demo login file");
  const text = readFileSync(path, "utf8");
  const email = /^Email:\s*(\S+)/m.exec(text)?.[1];
  const password = /^Password:\s*(\S+)/m.exec(text)?.[1];
  if (!email || !password) throw new Error("the demo login file has no Email: or Password: line");
  return { email, password };
}

/** Signs in through the login page as the demo owner; returns the "Demo" workspace's ID
 * (the owner may have other workspaces: the acceptance run's F1 makes one). */
export async function signInToDemo(page: Page): Promise<string> {
  const { email, password } = demoLogin();
  await page.goto("/login");
  await page.getByLabel("Email", { exact: true }).fill(email);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(/\/w\/[^/]+\/agents$/);
  const me = await page.request.get("/api/auth/me");
  expect(me.status()).toBe(200);
  const body = (await me.json()) as { workspaces: { id: string; name: string }[] };
  const demo = body.workspaces.find((w) => w.name === "Demo");
  if (!demo) throw new Error("the demo owner has no Demo workspace");
  return demo.id;
}

interface Item {
  id: string;
  name?: string;
}

/** The demo agent with this name, through the dashboard API. */
export async function agentId(page: Page, ws: string, name: string): Promise<string> {
  const reply = await page.request.get(`/api/workspaces/${ws}/agents?limit=200`);
  expect(reply.status()).toBe(200);
  const agent = ((await reply.json()) as { items: Item[] }).items.find((a) => a.name === name);
  if (!agent) throw new Error(`no agent ${name}`);
  return agent.id;
}

/** The newest item of a dashboard list (runs, incidents) for this agent. */
export async function newest(
  page: Page,
  ws: string,
  list: "runs" | "incidents",
  query: Record<string, string>,
): Promise<string> {
  const params = new URLSearchParams({ limit: "1", ...query });
  const reply = await page.request.get(`/api/workspaces/${ws}/${list}?${params}`);
  expect(reply.status()).toBe(200);
  const first = ((await reply.json()) as { items: Item[] }).items[0];
  if (!first) throw new Error(`no ${list} for ${params}`);
  return first.id;
}
