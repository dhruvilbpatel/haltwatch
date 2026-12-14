import { screen } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { AlertingBanner } from "@/components/incidents/alerting-banner";
import { DeliveryCard } from "@/components/incidents/delivery-card";
import { ToldBadge } from "@/components/incidents/told-badge";
import { WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

test.each([
  ["sent", "Sent"],
  ["pending", "Pending"],
  ["failed", "Failed"],
  ["nobody", "Nobody"],
  ["digest", "In digest"],
] as const)("told %s reads %s", (told, label) => {
  renderPage(<ToldBadge told={told} />);
  expect(screen.getByText(label)).toBeInTheDocument();
});

test("the banner asks owners to link when nobody is linked", async () => {
  server.use(
    http.get(`/api/workspaces/${WS}/alerting`, () =>
      HttpResponse.json({
        owners_total: 2,
        owners_linked: 0,
        bot_state: "polling",
        bot_responding: true,
      }),
    ),
  );
  renderPage(<AlertingBanner workspaceId={WS} canWrite />);
  expect(
    await screen.findByText(/Nobody gets Telegram alerts for this workspace/),
  ).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Account page" })).toHaveAttribute("href", "/account");
});

test("the banner says when Telegram isn't configured, and hides for viewers", async () => {
  server.use(
    http.get(`/api/workspaces/${WS}/alerting`, () =>
      HttpResponse.json({
        owners_total: 1,
        owners_linked: 0,
        bot_state: "off",
        bot_responding: false,
      }),
    ),
  );
  const { unmount } = renderPage(<AlertingBanner workspaceId={WS} canWrite />);
  expect(await screen.findByText("Telegram isn't configured on this server.")).toBeInTheDocument();
  unmount();
  renderPage(<AlertingBanner workspaceId={WS} canWrite={false} />);
  expect(screen.queryByText(/Telegram/)).not.toBeInTheDocument();
});

test("the delivery card lists recipients and errors", () => {
  renderPage(
    <DeliveryCard
      deliveries={[
        {
          user_email: "a@example.com",
          channel_type: "telegram",
          kind: "alert",
          status: "sent",
          attempts: 0,
          sent_at: "2026-10-11T10:00:00Z",
          edited_at: null,
          last_error: null,
        },
        {
          user_email: "b@example.com",
          channel_type: "telegram",
          kind: "alert",
          status: "failed",
          attempts: 5,
          sent_at: null,
          edited_at: null,
          last_error: "TransientError: Bad Gateway",
        },
      ]}
    />,
  );
  expect(screen.getByText("a@example.com")).toBeInTheDocument();
  expect(screen.getByText("TransientError: Bad Gateway")).toBeInTheDocument();
  expect(screen.getByText("Failed")).toBeInTheDocument();
});
