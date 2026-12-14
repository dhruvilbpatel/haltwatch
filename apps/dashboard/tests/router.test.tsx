import { createMemoryHistory } from "@tanstack/react-router";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { createDashboard } from "@/app";
import { LAST_WORKSPACE_KEY } from "@/lib/storage";
import { makeAgent, makeMe, makeUser, makeWorkspace, page, WS, WS2 } from "./data";
import { FakeEventSource } from "./live/fake-event-source";
import { server } from "./msw";

const unauthorized = () =>
  HttpResponse.json(
    { error: { code: "unauthorized", message: "Authentication required", request_id: "r" } },
    { status: 401 },
  );

function serveSignedIn(me = makeMe()) {
  server.use(
    http.get("/api/auth/me", () => HttpResponse.json(me)),
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace())),
    http.get(`/api/workspaces/${WS2}`, () =>
      HttpResponse.json(makeWorkspace({ id: WS2, name: "Client A", role: "viewer" })),
    ),
    http.get("/api/workspaces/:id/agents", () => HttpResponse.json(page([makeAgent()]))),
    http.get("/api/workspaces/:id/runs", () => HttpResponse.json(page([]))),
    http.get("/api/workspaces/:id/incidents/summary", () =>
      HttpResponse.json({ open: 0, acknowledged: 0 }),
    ),
    http.get("/api/workspaces/:id/approvals/summary", () => HttpResponse.json({ pending: 0 })),
  );
}

function start(path: string) {
  FakeEventSource.reset();
  vi.stubGlobal("EventSource", FakeEventSource);
  const { router, Dashboard } = createDashboard(createMemoryHistory({ initialEntries: [path] }));
  render(<Dashboard />);
  return { router, user: userEvent.setup() };
}

test("a signed-out deep link goes to sign-in and comes back afterwards", async () => {
  let signedIn = false;
  server.use(
    http.get("/api/auth/me", () => (signedIn ? HttpResponse.json(makeMe()) : unauthorized())),
    http.post("/api/auth/login", () => {
      signedIn = true;
      return HttpResponse.json(makeUser());
    }),
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace())),
    http.get("/api/workspaces/:id/agents", () => HttpResponse.json(page([]))),
    http.get("/api/workspaces/:id/runs", () => HttpResponse.json(page([]))),
    http.get("/api/workspaces/:id/incidents/summary", () =>
      HttpResponse.json({ open: 0, acknowledged: 0 }),
    ),
    http.get("/api/workspaces/:id/approvals/summary", () => HttpResponse.json({ pending: 0 })),
  );
  const { router, user } = start(`/w/${WS}/runs?status=failed`);
  expect(await screen.findByText("Sign in to Haltwatch")).toBeInTheDocument();
  expect(router.state.location.pathname).toBe("/login");
  expect(router.state.location.search).toEqual({ next: `/w/${WS}/runs?status=failed` });
  await user.type(screen.getByLabelText("Email"), "owner@example.com");
  await user.type(screen.getByLabelText("Password"), "correct horse battery");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  await waitFor(() => expect(router.state.location.pathname).toBe(`/w/${WS}/runs`));
  expect(router.state.location.search).toEqual({ status: "failed" });
  expect(await screen.findByRole("heading", { name: "Runs" })).toBeInTheDocument();
});

test("a flagged user can only reach the change-password page", async () => {
  serveSignedIn(makeMe({ user: makeUser({ must_change_password: true }) }));
  const { router } = start(`/w/${WS}/agents`);
  expect(await screen.findByText("Choose your own password")).toBeInTheDocument();
  expect(router.state.location.pathname).toBe("/change-password");
});

test("home opens the last-used workspace, or the first", async () => {
  serveSignedIn();
  window.localStorage.setItem(LAST_WORKSPACE_KEY, WS2);
  const first = start("/");
  await waitFor(() => expect(first.router.state.location.pathname).toBe(`/w/${WS2}/agents`));
});

test("home falls back to the first workspace when the remembered one is gone", async () => {
  serveSignedIn();
  window.localStorage.setItem(LAST_WORKSPACE_KEY, "0190a000-0000-7000-8000-00000000dead");
  const { router } = start("/");
  await waitFor(() => expect(router.state.location.pathname).toBe(`/w/${WS}/agents`));
});

test("a workspace you can't see is 'Workspace not found'", async () => {
  serveSignedIn();
  server.use(
    http.get("/api/workspaces/0190a000-0000-7000-8000-0000000000ff", () =>
      HttpResponse.json(
        { error: { code: "not_found", message: "Workspace not found", request_id: "r" } },
        { status: 404 },
      ),
    ),
  );
  // The 404 reaches the route's error boundary on purpose; React and the router log that in dev.
  const error = vi.spyOn(console, "error").mockImplementation(() => undefined);
  const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
  start("/w/0190a000-0000-7000-8000-0000000000ff/agents");
  expect(await screen.findByRole("heading", { name: "Workspace not found" })).toBeInTheDocument();
  expect(warn).toHaveBeenCalledWith(expect.stringContaining("Error in route match"));
  error.mockRestore();
  warn.mockRestore();
});

test("organization pages are for organization owners only", async () => {
  serveSignedIn(makeMe({ user: makeUser({ role: "member" }) }));
  const { router } = start("/org/members");
  await waitFor(() => expect(router.state.location.pathname).toBe(`/w/${WS}/agents`));
});

test("unknown paths say so", async () => {
  serveSignedIn();
  start("/definitely/not/here");
  expect(await screen.findByRole("heading", { name: "Page not found" })).toBeInTheDocument();
});

test("the shell shows navigation, the live state and switches workspaces", async () => {
  serveSignedIn();
  const { router, user } = start(`/w/${WS}/agents`);
  const nav = await screen.findByRole("navigation", { name: "Main" });
  expect(nav).toHaveTextContent("Agents");
  expect(nav).toHaveTextContent("People"); // the default user is an organization owner
  expect(screen.getByText("Reconnecting…")).toBeInTheDocument();
  act(() => FakeEventSource.latest().open());
  expect(screen.getByText("Live")).toBeInTheDocument();
  expect(FakeEventSource.latest().url).toBe(`/api/workspaces/${WS}/events`);
  await user.selectOptions(screen.getByLabelText("Workspace"), WS2);
  await waitFor(() => expect(router.state.location.pathname).toBe(`/w/${WS2}/agents`));
  // Written by an effect after the new route renders, so it can land just after the URL changes.
  await waitFor(() => expect(window.localStorage.getItem(LAST_WORKSPACE_KEY)).toBe(WS2));
});

test("a 401 from any query sends you to sign in", async () => {
  serveSignedIn();
  server.use(http.get("/api/workspaces/:id/agents", unauthorized));
  const { router } = start(`/w/${WS}/agents`);
  await waitFor(() => expect(router.state.location.pathname).toBe("/login"));
  expect(router.state.location.search).toEqual({ next: `/w/${WS}/agents` });
});

test("a workspace you can't access opens no live stream and says so", async () => {
  serveSignedIn();
  const unknown = "0190a000-0000-7000-8000-0000000000ff";
  server.use(
    http.get(`/api/workspaces/${unknown}`, () =>
      HttpResponse.json(
        { error: { code: "not_found", message: "Workspace not found", request_id: "r" } },
        { status: 404 },
      ),
    ),
  );
  start(`/w/${unknown}/agents`);
  expect(await screen.findByRole("heading", { name: "Workspace not found" })).toBeInTheDocument();
  expect(FakeEventSource.instances).toHaveLength(0);
});

test("losing access mid-session replaces the page with 'Workspace not found'", async () => {
  serveSignedIn();
  start(`/w/${WS}/agents`);
  expect(await screen.findByRole("heading", { name: "Agents" })).toBeInTheDocument();
  server.use(
    http.get(`/api/workspaces/${WS}`, () =>
      HttpResponse.json(
        { error: { code: "not_found", message: "Workspace not found", request_id: "r" } },
        { status: 404 },
      ),
    ),
  );
  act(() => FakeEventSource.latest().fail({ closed: true }));
  expect(await screen.findByRole("heading", { name: "Workspace not found" })).toBeInTheDocument();
});
