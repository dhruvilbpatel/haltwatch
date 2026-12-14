import { act, screen, waitFor, within } from "@testing-library/react";
import { delay, http, HttpResponse } from "msw";
import { toast } from "sonner";
import { vi } from "vitest";
import { NewWorkspacePage } from "@/pages/new-workspace";
import { NoWorkspacePage } from "@/pages/no-workspace";
import { OrgMembersPage } from "@/pages/org-members";
import { makeMe, makeOrgUser, makeWorkspace, WS, WS2 } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

const me = makeMe();
const owner = makeOrgUser({
  id: me.user.id,
  email: me.user.email,
  role: "owner",
  last_login_at: "2026-10-09T11:00:00Z",
  workspaces: [{ workspace_id: WS, name: "Main", role: "owner" }],
});
const flagged = makeOrgUser({
  email: "fresh@example.com",
  must_change_password: true,
});
const gone = makeOrgUser({
  email: "gone@example.com",
  disabled_at: "2026-10-05T00:00:00Z",
});

function serve() {
  const calls: { method: string; path: string; body: unknown }[] = [];
  const record = async (request: Request) => {
    const text = await request.text();
    calls.push({
      method: request.method,
      path: new URL(request.url).pathname,
      body: text ? JSON.parse(text) : undefined,
    });
  };
  server.use(
    http.get("/api/auth/me", () => HttpResponse.json(me)),
    http.get("/api/org/users", () => HttpResponse.json([owner, flagged, gone])),
    http.get("/api/org/workspaces", () =>
      HttpResponse.json([{ id: WS, name: "Main" }]),
    ),
    http.post("/api/org/users", async ({ request }) => {
      await record(request);
      const body = calls.at(-1)!.body as { email: string };
      if (body.email === "taken@example.com") {
        return HttpResponse.json(
          {
            error: {
              code: "conflict",
              message: "This email is already in use",
              request_id: "r",
            },
          },
          { status: 409 },
        );
      }
      return HttpResponse.json(
        {
          user: makeOrgUser({
            id: "0190a000-0000-7000-8000-0000000000ee",
            email: body.email,
            must_change_password: true,
          }),
          temporary_password: "TempPassw0rdXYZ12345",
        },
        { status: 201 },
      );
    }),
    http.put(
      "/api/org/users/:userId/workspaces/:workspaceId",
      async ({ request }) => {
        await record(request);
        return new HttpResponse(null, { status: 204 });
      },
    ),
    http.post("/api/org/users/:userId/reset-password", async ({ request }) => {
      await record(request);
      return HttpResponse.json({ temporary_password: "ResetPassw0rd1234567" });
    }),
    http.post("/api/org/users/:userId/:action", async ({ request }) => {
      await record(request);
      return HttpResponse.json(gone);
    }),
  );
  return calls;
}

test("lists people with status, roles and workspaces; your own row has no actions", async () => {
  serve();
  renderPage(<OrgMembersPage />);
  await screen.findByText("You"); // who "you" are comes from /api/auth/me
  const rows = within(screen.getByRole("table")).getAllByRole("row").slice(1);
  const byEmail = (email: string) =>
    rows.find((row) => row.textContent?.includes(email))!;
  expect(within(byEmail(owner.email)).getByText("You")).toBeInTheDocument();
  expect(
    within(byEmail(owner.email)).getByText("Main · Owner"),
  ).toBeInTheDocument();
  expect(
    within(byEmail(owner.email)).getAllByRole("button").map((b) => b.textContent),
  ).toEqual(["My access"]);
  expect(
    within(byEmail("fresh@example.com")).getByText("Must change password"),
  ).toBeInTheDocument();
  expect(
    within(byEmail("gone@example.com")).getByText("Disabled"),
  ).toBeInTheDocument();
  expect(
    within(byEmail("gone@example.com")).getByRole("button", {
      name: "Enable gone@example.com",
    }),
  ).toBeInTheDocument();
});

test("adding a person gives them a workspace role and shows the temporary password once", async () => {
  const calls = serve();
  const { user } = renderPage(<OrgMembersPage />);
  await user.click(await screen.findByRole("button", { name: "Add person" }));
  const dialog = await screen.findByRole("dialog", { name: "Add a person" });
  await user.type(
    within(dialog).getByLabelText("Email"),
    "new.person@example.com",
  );
  await user.selectOptions(within(dialog).getByLabelText("Workspace"), WS);
  await user.selectOptions(
    within(dialog).getByLabelText("Workspace role"),
    "owner",
  );
  await user.click(within(dialog).getByRole("button", { name: "Add person" }));
  expect(await screen.findByTestId("secret-value")).toHaveTextContent(
    "TempPassw0rdXYZ12345",
  );
  expect(calls).toEqual([
    {
      method: "POST",
      path: "/api/org/users",
      body: { email: "new.person@example.com", role: "member" },
    },
    {
      method: "PUT",
      path: `/api/org/users/0190a000-0000-7000-8000-0000000000ee/workspaces/${WS}`,
      body: { role: "owner" },
    },
  ]);
  await user.click(screen.getByRole("button", { name: "Done" }));
  await waitFor(() =>
    expect(screen.queryByText("TempPassw0rdXYZ12345")).not.toBeInTheDocument(),
  );
});

test("an email in use is shown on the field", async () => {
  serve();
  const { user } = renderPage(<OrgMembersPage />);
  await user.click(await screen.findByRole("button", { name: "Add person" }));
  const dialog = await screen.findByRole("dialog", { name: "Add a person" });
  await user.type(within(dialog).getByLabelText("Email"), "taken@example.com");
  await user.click(within(dialog).getByRole("button", { name: "Add person" }));
  expect(
    await within(dialog).findByText("This email is already in use"),
  ).toBeInTheDocument();
});

test("resetting a password shows the new temporary password", async () => {
  const calls = serve();
  const { user } = renderPage(<OrgMembersPage />);
  await user.click(
    await screen.findByRole("button", {
      name: "Reset password for fresh@example.com",
    }),
  );
  await user.click(
    await screen.findByRole("button", { name: "Reset password" }),
  );
  expect(await screen.findByTestId("secret-value")).toHaveTextContent(
    "ResetPassw0rd1234567",
  );
  expect(calls.at(-1)!.path).toBe(
    `/api/org/users/${flagged.id}/reset-password`,
  );
});

test("disabling asks first", async () => {
  const calls = serve();
  const { user } = renderPage(<OrgMembersPage />);
  await user.click(
    await screen.findByRole("button", { name: "Disable fresh@example.com" }),
  );
  await user.click(await screen.findByRole("button", { name: "Disable" }));
  await waitFor(() =>
    expect(calls.at(-1)!.path).toBe(`/api/org/users/${flagged.id}/disable`),
  );
});

test("creating a workspace opens it", async () => {
  let body: unknown;
  server.use(
    http.get("/api/auth/me", () => HttpResponse.json(me)),
    http.post("/api/workspaces", async ({ request }) => {
      body = await request.json();
      return HttpResponse.json(
        makeWorkspace({
          id: "0190a000-0000-7000-8000-0000000000f1",
          name: "Client B",
        }),
        { status: 201 },
      );
    }),
  );
  const { user, router } = renderPage(<NewWorkspacePage />, {
    path: "/org/workspaces/new",
  });
  await user.type(await screen.findByLabelText("Name"), "Client B");
  await user.selectOptions(screen.getByLabelText("Time zone"), "UTC");
  await user.click(screen.getByRole("button", { name: "Create workspace" }));
  await waitFor(() =>
    expect(router.state.location.pathname).toBe(
      "/w/0190a000-0000-7000-8000-0000000000f1/agents",
    ),
  );
  expect(body).toEqual({ name: "Client B", time_zone: "UTC" });
});

test("no workspace: owners can create one, others are told whom to ask", async () => {
  const first = renderPage(<NoWorkspacePage isOrgOwner />);
  expect(
    await screen.findByRole("link", { name: "Create a workspace" }),
  ).toHaveAttribute("href", "/org/workspaces/new");
  first.unmount();
  renderPage(<NoWorkspacePage isOrgOwner={false} />);
  expect(
    await screen.findByText(/Ask your organization owner/),
  ).toBeInTheDocument();
});

test("no row offers actions until we know who you are", async () => {
  serve();
  server.use(
    http.get("/api/auth/me", async () => {
      await delay(150);
      return HttpResponse.json(me);
    }),
  );
  renderPage(<OrgMembersPage />);
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 60)); // users are in; /api/auth/me is not
  });
  expect(
    screen.queryByRole("button", { name: /Disable|Reset password/ }),
  ).not.toBeInTheDocument();
  await screen.findByText("You");
  expect(
    screen.getByRole("button", { name: "Disable fresh@example.com" }),
  ).toBeInTheDocument();
});

test("a refused role change (last owner) is shown and the select reverts", async () => {
  serve();
  const error = vi.spyOn(toast, "error").mockImplementation(() => "");
  server.use(
    http.put("/api/org/users/:userId/workspaces/:workspaceId", () =>
      HttpResponse.json(
        {
          error: {
            code: "conflict",
            message: "A workspace needs at least one owner",
            request_id: "r",
          },
        },
        { status: 409 },
      ),
    ),
  );
  const target = makeOrgUser({
    email: "co@example.com",
    workspaces: [{ workspace_id: WS, name: "Main", role: "owner" }],
  });
  server.use(
    http.get("/api/org/users", () => HttpResponse.json([owner, target])),
  );
  const { user } = renderPage(<OrgMembersPage />);
  await user.click(
    await screen.findByRole("button", {
      name: "Workspace access for co@example.com",
    }),
  );
  const select = await screen.findByLabelText("Role in Main");
  await user.selectOptions(select, "viewer");
  await waitFor(() =>
    expect(error).toHaveBeenCalledWith(
      "A workspace needs at least one owner",
      expect.anything(),
    ),
  );
  expect(select).toHaveValue("owner");
});

test("removing a workspace membership asks first", async () => {
  const calls = serve();
  server.use(
    http.delete(
      "/api/org/users/:userId/workspaces/:workspaceId",
      async ({ request }) => {
        calls.push({
          method: request.method,
          path: new URL(request.url).pathname,
          body: undefined,
        });
        return new HttpResponse(null, { status: 204 });
      },
    ),
  );
  const target = makeOrgUser({
    email: "co@example.com",
    workspaces: [{ workspace_id: WS, name: "Main", role: "viewer" }],
  });
  server.use(
    http.get("/api/org/users", () => HttpResponse.json([owner, target])),
  );
  const { user } = renderPage(<OrgMembersPage />);
  await user.click(
    await screen.findByRole("button", {
      name: "Workspace access for co@example.com",
    }),
  );
  await user.click(
    await screen.findByRole("button", { name: "Remove from Main" }),
  );
  const confirm = await screen.findByRole("alertdialog", {
    name: "Remove co@example.com from Main?",
  });
  expect(calls).toEqual([]); // nothing is sent until confirmed
  await user.click(
    within(confirm).getByRole("button", { name: "Remove access" }),
  );
  await waitFor(() =>
    expect(calls).toEqual([
      {
        method: "DELETE",
        path: `/api/org/users/${target.id}/workspaces/${WS}`,
        body: undefined,
      },
    ]),
  );
});

test("cancelling the removal sends nothing", async () => {
  const calls = serve();
  server.use(
    http.delete(
      "/api/org/users/:userId/workspaces/:workspaceId",
      ({ request }) => {
        calls.push({
          method: request.method,
          path: new URL(request.url).pathname,
          body: undefined,
        });
        return new HttpResponse(null, { status: 204 });
      },
    ),
  );
  const target = makeOrgUser({
    email: "co@example.com",
    workspaces: [{ workspace_id: WS, name: "Main", role: "viewer" }],
  });
  server.use(
    http.get("/api/org/users", () => HttpResponse.json([owner, target])),
  );
  const { user } = renderPage(<OrgMembersPage />);
  await user.click(
    await screen.findByRole("button", {
      name: "Workspace access for co@example.com",
    }),
  );
  await user.click(
    await screen.findByRole("button", { name: "Remove from Main" }),
  );
  const confirm = await screen.findByRole("alertdialog");
  await user.click(within(confirm).getByRole("button", { name: "Cancel" }));
  await waitFor(() =>
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument(),
  );
  expect(calls).toEqual([]);
  expect(
    screen.getByRole("dialog", { name: /Workspace access/ }),
  ).toBeInTheDocument();
});

test("an organization owner adds themselves to a workspace or becomes its owner", async () => {
  const self = makeOrgUser({
    id: me.user.id,
    email: me.user.email,
    role: "owner",
    workspaces: [{ workspace_id: WS2, name: "Client A", role: "viewer" }],
  });
  const puts: { url: string; body: unknown }[] = [];
  server.use(
    http.get("/api/auth/me", () => HttpResponse.json(me)),
    http.get("/api/org/users", () => HttpResponse.json([self])),
    http.get("/api/org/workspaces", () =>
      HttpResponse.json([
        { id: WS, name: "Main" },
        { id: WS2, name: "Client A" },
        { id: "0190a000-0000-7000-8000-0000000000c3", name: "Client B" },
      ]),
    ),
    http.put("/api/org/users/:userId/workspaces/:workspaceId", async ({ request }) => {
      puts.push({ url: new URL(request.url).pathname, body: await request.json() });
      return new HttpResponse(null, { status: 204 });
    }),
  );
  const { user } = renderPage(<OrgMembersPage />);
  await user.click(await screen.findByRole("button", { name: "My access" }));
  const dialog = await screen.findByRole("dialog");
  await user.click(await within(dialog).findByRole("button", { name: "Make me owner of Client A" }));
  await user.click(within(dialog).getByRole("button", { name: "Add me to Main as owner" }));
  await waitFor(() =>
    expect(puts).toEqual([
      { url: `/api/org/users/${me.user.id}/workspaces/${WS2}`, body: { role: "owner" } },
      { url: `/api/org/users/${me.user.id}/workspaces/${WS}`, body: { role: "owner" } },
    ]),
  );
});
