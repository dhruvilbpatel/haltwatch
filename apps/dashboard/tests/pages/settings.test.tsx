import { screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { SettingsPage } from "@/pages/settings/settings";
import { makeApiKey, makeMe, makeOrgUser, makeUser, makeWorkspace, WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

const me = makeMe();
const self = me.user;
const viewerMember = { user_id: "0190a000-0000-7000-8000-0000000000cc", email: "viewer@example.com", role: "viewer", disabled: false };

function serve({
  role = "owner",
  orgRole = "owner",
}: { role?: "owner" | "viewer"; orgRole?: "owner" | "member" } = {}) {
  const calls: { method: string; path: string; body: unknown }[] = [];
  const record = async (request: Request) => {
    const text = await request.text();
    calls.push({
      method: request.method,
      path: new URL(request.url).pathname,
      body: text ? JSON.parse(text) : undefined,
    });
  };
  const keys = [makeApiKey({ name: "production" }), makeApiKey({ name: "old", revoked_at: "2026-10-02T00:00:00Z" })];
  server.use(
    http.get("/api/auth/me", () => HttpResponse.json(makeMe({ user: makeUser({ role: orgRole }) }))),
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace({ role, name: "Main" }))),
    http.patch(`/api/workspaces/${WS}`, async ({ request }) => {
      await record(request);
      return HttpResponse.json(makeWorkspace({ role, name: "Renamed" }));
    }),
    http.post(`/api/workspaces/${WS}/archive`, async ({ request }) => {
      await record(request);
      return HttpResponse.json(makeWorkspace({ archived_at: "2026-10-09T12:00:00Z" }));
    }),
    http.get(`/api/workspaces/${WS}/api-keys`, () => HttpResponse.json(keys)),
    http.post(`/api/workspaces/${WS}/api-keys`, async ({ request }) => {
      await record(request);
      return HttpResponse.json({ ...makeApiKey({ name: "ci" }), key: "hwk_ab12_FULLSECRETVALUE" }, { status: 201 });
    }),
    http.post(`/api/workspaces/${WS}/api-keys/:id/revoke`, async ({ request }) => {
      await record(request);
      return HttpResponse.json(makeApiKey({ revoked_at: "2026-10-09T12:00:00Z" }));
    }),
    http.get(`/api/workspaces/${WS}/members`, () =>
      HttpResponse.json([
        { user_id: self.id, email: self.email, role: "owner", disabled: false },
        viewerMember,
      ]),
    ),
    http.get("/api/org/users", () =>
      HttpResponse.json([
        makeOrgUser({ id: self.id, email: self.email, role: "owner" }),
        makeOrgUser({ id: viewerMember.user_id, email: viewerMember.email }),
        makeOrgUser({ id: "0190a000-0000-7000-8000-0000000000dd", email: "new@example.com" }),
      ]),
    ),
    http.put("/api/org/users/:userId/workspaces/:workspaceId", async ({ request }) => {
      await record(request);
      return new HttpResponse(null, { status: 204 });
    }),
    http.delete("/api/org/users/:userId/workspaces/:workspaceId", async ({ request }) => {
      await record(request);
      return new HttpResponse(null, { status: 204 });
    }),
  );
  return calls;
}

test("owners rename the workspace", async () => {
  const calls = serve();
  const { user } = renderPage(<SettingsPage workspaceId={WS} tab="general" onTabChange={() => undefined} />);
  const name = await screen.findByLabelText("Name");
  await user.clear(name);
  await user.type(name, "Renamed");
  await user.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() =>
    expect(calls).toContainEqual({ method: "PATCH", path: `/api/workspaces/${WS}`, body: { name: "Renamed" } }),
  );
});

test("archiving needs the typed name and returns home", async () => {
  const calls = serve();
  const { user, router } = renderPage(
    <SettingsPage workspaceId={WS} tab="general" onTabChange={() => undefined} />,
    { path: `/w/${WS}/settings` },
  );
  await user.click(await screen.findByRole("button", { name: "Archive workspace" }));
  const dialog = await screen.findByRole("alertdialog");
  await user.type(within(dialog).getByLabelText("Type Main to confirm"), "Main");
  await user.click(within(dialog).getByRole("button", { name: "Archive" }));
  await waitFor(() => expect(router.state.location.pathname).toBe("/"));
  expect(calls.map((c) => c.path)).toContain(`/api/workspaces/${WS}/archive`);
});

test("viewers see general settings read-only", async () => {
  serve({ role: "viewer", orgRole: "member" });
  renderPage(<SettingsPage workspaceId={WS} tab="general" onTabChange={() => undefined} />);
  expect(await screen.findByLabelText("Name")).toBeDisabled();
  expect(screen.queryByRole("button", { name: "Save changes" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Archive workspace" })).not.toBeInTheDocument();
});

test("a new key is shown once with the SDK snippet, then forgotten", async () => {
  const calls = serve();
  const { user } = renderPage(<SettingsPage workspaceId={WS} tab="keys" onTabChange={() => undefined} />);
  await user.click(await screen.findByRole("button", { name: "Create API key" }));
  await user.type(screen.getByLabelText("Key name"), "ci");
  await user.click(screen.getByRole("button", { name: "Create key" }));
  expect(await screen.findByTestId("secret-value")).toHaveTextContent("hwk_ab12_FULLSECRETVALUE");
  expect(screen.getByText(/HALTWATCH_API_KEY=hwk_ab12_FULLSECRETVALUE/)).toBeInTheDocument();
  expect(calls).toContainEqual({ method: "POST", path: `/api/workspaces/${WS}/api-keys`, body: { name: "ci" } });
  await user.click(screen.getByRole("button", { name: "Done" }));
  await waitFor(() => expect(screen.queryByText(/FULLSECRETVALUE/)).not.toBeInTheDocument());
});

test("owners revoke active keys; revoked keys say so", async () => {
  const calls = serve();
  const { user } = renderPage(<SettingsPage workspaceId={WS} tab="keys" onTabChange={() => undefined} />);
  expect(await screen.findByText("Revoked")).toBeInTheDocument();
  expect(screen.getAllByRole("button", { name: /^Revoke / })).toHaveLength(1);
  await user.click(screen.getByRole("button", { name: "Revoke production" }));
  await user.click(await screen.findByRole("button", { name: "Revoke key" }));
  await waitFor(() => expect(calls.some((c) => c.path.endsWith("/revoke"))).toBe(true));
});

test("viewers can't create or revoke keys", async () => {
  serve({ role: "viewer", orgRole: "member" });
  renderPage(<SettingsPage workspaceId={WS} tab="keys" onTabChange={() => undefined} />);
  await screen.findByText("production");
  expect(screen.queryByRole("button", { name: "Create API key" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /^Revoke / })).not.toBeInTheDocument();
});

test("organization owners manage members; their own row is locked", async () => {
  const calls = serve();
  const { user } = renderPage(<SettingsPage workspaceId={WS} tab="members" onTabChange={() => undefined} />);
  const role = await screen.findByLabelText("Role for viewer@example.com");
  expect(screen.queryByLabelText(`Role for ${self.email}`)).not.toBeInTheDocument();
  await user.selectOptions(role, "owner");
  await waitFor(() =>
    expect(calls).toContainEqual({
      method: "PUT",
      path: `/api/org/users/${viewerMember.user_id}/workspaces/${WS}`,
      body: { role: "owner" },
    }),
  );
  await user.click(screen.getByRole("button", { name: "Remove viewer@example.com" }));
  await user.click(await screen.findByRole("button", { name: "Remove access" }));
  await waitFor(() => expect(calls.some((c) => c.method === "DELETE")).toBe(true));
  await user.selectOptions(screen.getByLabelText("Person"), "new@example.com");
  await user.click(screen.getByRole("button", { name: "Give access" }));
  await waitFor(() =>
    expect(calls).toContainEqual({
      method: "PUT",
      path: `/api/org/users/0190a000-0000-7000-8000-0000000000dd/workspaces/${WS}`,
      body: { role: "viewer" },
    }),
  );
});

test("other members see the list read-only", async () => {
  serve({ role: "owner", orgRole: "member" });
  renderPage(<SettingsPage workspaceId={WS} tab="members" onTabChange={() => undefined} />);
  expect(await screen.findByText("viewer@example.com")).toBeInTheDocument();
  expect(screen.getByText("Organization owners manage who has access to this workspace.")).toBeInTheDocument();
  expect(screen.queryByLabelText("Role for viewer@example.com")).not.toBeInTheDocument();
});

test("switching tabs reports the new tab", async () => {
  serve();
  const onTabChange = vi.fn();
  const { user } = renderPage(<SettingsPage workspaceId={WS} tab="general" onTabChange={onTabChange} />);
  await user.click(await screen.findByRole("tab", { name: "API keys" }));
  expect(onTabChange).toHaveBeenCalledWith("keys");
});
