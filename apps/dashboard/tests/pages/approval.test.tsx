import { screen, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { ApprovalDetail } from "@/api/types";
import { ApprovalPage } from "@/pages/approval";
import { makeApproval, makeWorkspace, WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

function detail(overrides: Partial<ApprovalDetail> = {}): ApprovalDetail {
  return {
    approval: makeApproval({ id: "req-1" }),
    preview: { to: "client@acme.com", api_key: "••••••" },
    preview_wiped_at: null,
    rule_pattern: "send_*",
    timeout_s: 600,
    trace_id: "c".repeat(32),
    waiting_seen_at: "2026-10-09T12:00:00Z",
    deliveries: [],
    ...overrides,
  };
}

function serve(body: ApprovalDetail, conflict = false, role: "owner" | "viewer" = "owner") {
  server.use(
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace({ role }))),
    http.get(`/api/workspaces/${WS}/approvals/req-1`, () => HttpResponse.json(body)),
    http.post(`/api/workspaces/${WS}/approvals/req-1/approve`, () =>
      conflict
        ? HttpResponse.json({ error: { code: "already_decided", message: "Already denied by bob@example.com at 12:03.", request_id: "r" } }, { status: 409 })
        : HttpResponse.json(body),
    ),
  );
}

test("shows the arguments, the rule and the agent's last check", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true, now: new Date("2026-10-09T12:00:30Z") });
  serve(detail());
  renderPage(<ApprovalPage workspaceId={WS} approvalId="req-1" />);
  expect(await screen.findByText("client@acme.com")).toBeInTheDocument();
  expect(screen.getByText("••••••")).toBeInTheDocument();
  expect(screen.getByText("send_*")).toBeInTheDocument();
  expect(screen.getByText(/Agent last checked/)).toBeInTheDocument();
});

test("a wiped preview and a decided request", async () => {
  serve(detail({ preview: null, preview_wiped_at: "2026-11-09T00:00:00Z", approval: makeApproval({ id: "req-1", status: "approved", decided_by_email: "bob@example.com", decided_via: "dashboard", decided_at: "2026-10-09T12:03:00Z" }) }));
  renderPage(<ApprovalPage workspaceId={WS} approvalId="req-1" />);
  expect(await screen.findByText("Arguments removed after 30 days")).toBeInTheDocument();
  expect(screen.getByText("Approved")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();
});

test("a 409 shows what happened", async () => {
  serve(detail(), true);
  const { user } = renderPage(<ApprovalPage workspaceId={WS} approvalId="req-1" />);
  await user.click(await screen.findByRole("button", { name: "Approve" }));
  expect(await screen.findByText("Already denied by bob@example.com at 12:03.")).toBeInTheDocument();
});

test("a stale waiting_seen_at says the agent stopped checking", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true, now: new Date("2026-10-09T12:05:00Z") });
  serve(detail());
  renderPage(<ApprovalPage workspaceId={WS} approvalId="req-1" />);
  expect(await screen.findByText(/The agent stopped checking 5 min ago/)).toBeInTheDocument();
  expect(within(document.body).queryByText(/Agent last checked/)).not.toBeInTheDocument();
});

test("a viewer sees the request but cannot decide it", async () => {
  serve(detail(), false, "viewer");
  renderPage(<ApprovalPage workspaceId={WS} approvalId="req-1" />);
  expect(await screen.findByText("client@acme.com")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Deny" })).not.toBeInTheDocument();
});
