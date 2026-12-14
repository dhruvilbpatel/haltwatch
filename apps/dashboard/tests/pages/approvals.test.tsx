import { screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { ApprovalsPage } from "@/pages/approvals";
import { makeApproval, makeWorkspace, page, WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

function serve(pending = [makeApproval()], history = [makeApproval({ status: "denied", decided_by_email: "bob@example.com", decided_via: "telegram", decided_at: "2026-10-09T12:03:00Z" })], role: "owner" | "viewer" = "owner") {
  const decided: { path: string; body: unknown }[] = [];
  server.use(
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace({ role }))),
    http.get(`/api/workspaces/${WS}/approvals`, ({ request }) => {
      const status = new URL(request.url).searchParams.get("status");
      return HttpResponse.json(page(status === "pending" ? pending : history));
    }),
    http.post(`/api/workspaces/${WS}/approvals/:id/:action`, async ({ params, request }) => {
      decided.push({ path: `${String(params.id)}/${String(params.action)}`, body: await request.json().catch(() => null) });
      return HttpResponse.json({ approval: makeApproval({ status: "approved" }), preview: {}, preview_wiped_at: null, rule_pattern: "send_email", timeout_s: 600, trace_id: null, waiting_seen_at: null, deliveries: [] });
    }),
  );
  return { decided };
}

test("pending rows show a countdown and approve inline", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true, now: new Date("2026-10-09T12:02:18Z") });
  const row = makeApproval();
  const { decided } = serve([row]);
  const { user } = renderPage(<ApprovalsPage workspaceId={WS} tab="pending" onTabChange={() => undefined} />);
  expect(await screen.findByText("send_email")).toBeInTheDocument();
  expect(screen.getByText("Expires in 7:42")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Approve" }));
  await waitFor(() => expect(decided).toEqual([{ path: `${row.id}/approve`, body: null }]));
});

test("deny asks for an optional reason", async () => {
  const row = makeApproval();
  const { decided } = serve([row]);
  const { user } = renderPage(<ApprovalsPage workspaceId={WS} tab="pending" onTabChange={() => undefined} />);
  await user.click(await screen.findByRole("button", { name: "Deny" }));
  const dialog = screen.getByRole("dialog");
  await user.type(within(dialog).getByLabelText("Reason (optional)"), "wrong recipient");
  await user.click(within(dialog).getByRole("button", { name: "Deny tool call" }));
  await waitFor(() => expect(decided[0]).toEqual({ path: `${row.id}/deny`, body: { reason: "wrong recipient" } }));
});

test("history shows who decided and how", async () => {
  serve();
  renderPage(<ApprovalsPage workspaceId={WS} tab="history" onTabChange={() => undefined} />);
  expect(await screen.findByText("Denied")).toBeInTheDocument();
  expect(screen.getByText("bob@example.com on Telegram")).toBeInTheDocument();
});

test("viewers see requests but get no decision buttons", async () => {
  serve([makeApproval()], [], "viewer");
  renderPage(<ApprovalsPage workspaceId={WS} tab="pending" onTabChange={() => undefined} />);
  expect(await screen.findByText("send_email")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Deny" })).not.toBeInTheDocument();
});

test("empty states read well", async () => {
  serve([], []);
  renderPage(<ApprovalsPage workspaceId={WS} tab="pending" onTabChange={() => undefined} />);
  expect(await screen.findByText("No tool calls are waiting.")).toBeInTheDocument();
});

test("an agent filter is shown, can be cleared, and has its own empty text", async () => {
  serve([], []);
  renderPage(<ApprovalsPage workspaceId={WS} tab="pending" agentId="agent-1" onTabChange={() => undefined} />);
  expect(await screen.findByText("No tool calls from this agent are waiting.")).toBeInTheDocument();
  expect(screen.getByText(/Filtered to one agent/)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Show all agents" })).toBeInTheDocument();
});
