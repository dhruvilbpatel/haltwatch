import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { Sidebar } from "@/components/layout/sidebar";
import { makeMe, WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

test("the open incident badge uses the destructive foreground token", async () => {
  server.use(
    http.get(`/api/workspaces/${WS}/incidents/summary`, () =>
      HttpResponse.json({ open: 3, acknowledged: 0 }),
    ),
  );
  renderPage(<Sidebar me={makeMe()} workspaceId={WS} />);
  const badge = (await screen.findByText("open incidents", { exact: false })).parentElement;
  expect(badge).toHaveTextContent("3 open incidents");
  expect(badge).toHaveClass("bg-destructive", "text-destructive-foreground");
  expect(badge).not.toHaveClass("text-white");
});

test("the destructive foreground token exists in light and dark themes", () => {
  const css = readFileSync(resolve(__dirname, "../../src/styles/globals.css"), "utf8");
  expect(css.match(/--destructive-foreground:/g)).toHaveLength(2);
  expect(css).toContain("--color-destructive-foreground: var(--destructive-foreground);");
});

test("the Approvals link shows how many tool calls are waiting", async () => {
  server.use(
    http.get(`/api/workspaces/${WS}/approvals/summary`, () => HttpResponse.json({ pending: 2 })),
  );
  renderPage(<Sidebar me={makeMe()} workspaceId={WS} />);
  const link = await screen.findByRole("link", { name: /Approvals/ });
  await waitFor(() => expect(link).toHaveTextContent("2 pending approvals"));
});
