import { screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { toast } from "sonner";
import type { BotStatus, Channel } from "@/api/types";
import { AccountPage } from "@/pages/account";
import { makeBotStatus, makeChannel, makePreference } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

function serve(state: { channels: Channel[]; bot?: BotStatus }) {
  const calls: { method: string; path: string; body?: unknown }[] = [];
  server.use(
    http.get("/api/me/channels", () =>
      HttpResponse.json({
        channels: state.channels,
        bot: state.bot ?? makeBotStatus(),
      }),
    ),
    http.post("/api/me/channels/telegram/link-code", () => {
      calls.push({ method: "POST", path: "link-code" });
      return HttpResponse.json(
        {
          code: "ABCDE12345",
          expires_at: new Date(Date.now() + 600_000).toISOString(),
          deep_link: "https://t.me/haltwatch_test_bot?start=ABCDE12345",
        },
        { status: 201 },
      );
    }),
    http.patch("/api/me/channels/:id", async ({ request }) => {
      const body = (await request.json()) as { enabled: boolean };
      calls.push({ method: "PATCH", path: "channel", body });
      return HttpResponse.json({ ...state.channels[0], ...body });
    }),
    http.delete("/api/me/channels/:id", () => {
      calls.push({ method: "DELETE", path: "channel" });
      state.channels = [];
      return new HttpResponse(null, { status: 204 });
    }),
    http.post("/api/me/channels/:id/test", () => {
      calls.push({ method: "POST", path: "test" });
      return HttpResponse.json({ queued: true }, { status: 202 });
    }),
    http.get("/api/me/alert-preferences", () =>
      HttpResponse.json({
        types: [
          { key: "budget_exceeded", label: "Budget exceeded" },
          { key: "budget_soft", label: "Budget soft alert" },
        ],
        workspaces: [makePreference()],
      }),
    ),
  );
  return calls;
}

test("linking shows the code, the deep link and a QR code, then flips to linked", async () => {
  const state = { channels: [] as Channel[] };
  serve(state);
  const { user } = renderPage(<AccountPage />);
  expect(
    await screen.findByText("Connected as @haltwatch_test_bot"),
  ).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Link Telegram" }));
  expect(await screen.findByText("ABCDE12345")).toBeInTheDocument();
  expect(
    screen.getByRole("link", { name: "Open in Telegram" }),
  ).toHaveAttribute("href", "https://t.me/haltwatch_test_bot?start=ABCDE12345");
  expect(
    screen.getByRole("img", {
      name: "QR code for https://t.me/haltwatch_test_bot?start=ABCDE12345",
    }),
  ).toBeInTheDocument();
  expect(screen.getByText(/Expires in \d+:\d\d/)).toBeInTheDocument();
  state.channels = [makeChannel()];
  expect(
    await screen.findByText(/Linked as @dhruvil/, {}, { timeout: 4000 }),
  ).toBeInTheDocument();
});

test("the link button explains why the bot can't link", async () => {
  serve({
    channels: [],
    bot: makeBotStatus({
      state: "conflict",
      responding: false,
      detail: "Another Haltwatch is polling this bot",
    }),
  });
  renderPage(<AccountPage />);
  expect(
    await screen.findByText("Another Haltwatch is polling this bot"),
  ).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Link Telegram" })).toBeDisabled();
});

test("off and not responding states", async () => {
  serve({
    channels: [],
    bot: makeBotStatus({ state: "off", responding: false, bot_username: null }),
  });
  renderPage(<AccountPage />);
  expect(
    await screen.findByText(
      "Telegram isn't configured on this server (set HALTWATCH_TELEGRAM_BOT_TOKEN)",
    ),
  ).toBeInTheDocument();
});

test("a linked owner sends a test, pauses alerts and unlinks", async () => {
  const calls = serve({ channels: [makeChannel()] });
  const success = vi.spyOn(toast, "success");
  const { user } = renderPage(<AccountPage />);
  await user.click(
    await screen.findByRole("button", { name: "Send test message" }),
  );
  await waitFor(() =>
    expect(success).toHaveBeenCalledWith("Test message queued"),
  );
  await waitFor(() => expect(calls.some((c) => c.path === "test")).toBe(true));
  await user.click(screen.getByRole("switch", { name: "Pause all alerts" }));
  await waitFor(() =>
    expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({
      enabled: false,
    }),
  );
  await user.click(screen.getByRole("button", { name: "Unlink" }));
  await user.click(
    await screen.findByRole("button", { name: "Unlink Telegram" }),
  );
  await waitFor(() =>
    expect(calls.some((c) => c.method === "DELETE")).toBe(true),
  );
});

test("a delivery error asks the user to link again", async () => {
  serve({
    channels: [
      makeChannel({
        delivery_error: "Forbidden",
        delivery_error_at: "2026-10-11T10:00:00Z",
      }),
    ],
  });
  renderPage(<AccountPage />);
  expect(
    await screen.findByText(
      /Telegram can't reach you: you blocked the bot, or the bot changed/,
    ),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Link again" }),
  ).toBeInTheDocument();
});

test("linking the same chat again closes the code panel once the channel is verified", async () => {
  const before = makeChannel({
    delivery_error: "Forbidden",
    delivery_error_at: "2026-10-11T10:00:00Z",
    verified_at: "2026-10-01T10:00:00Z",
  });
  const state = { channels: [before] };
  serve(state);
  const { user } = renderPage(<AccountPage />);
  await user.click(await screen.findByRole("button", { name: "Link again" }));
  expect(await screen.findByText("ABCDE12345")).toBeInTheDocument();
  // The bot relinks the same chat in place: same id, a new verified_at, no delivery error.
  state.channels = [
    {
      ...before,
      delivery_error: null,
      delivery_error_at: null,
      verified_at: "2026-10-11T11:00:00Z",
    },
  ];
  await waitFor(
    () => expect(screen.queryByText("ABCDE12345")).not.toBeInTheDocument(),
    {
      timeout: 4000,
    },
  );
  expect(
    screen.queryByRole("button", { name: "Link again" }),
  ).not.toBeInTheDocument();
}, 10_000);

test("an owner turns a type off and the change saves on its own", async () => {
  const saved: unknown[] = [];
  serve({ channels: [makeChannel()] });
  server.use(
    http.put("/api/me/alert-preferences/:ws", async ({ request }) => {
      const body = await request.json();
      saved.push(body);
      return HttpResponse.json({ ...makePreference(), ...(body as object) });
    }),
  );
  const { user } = renderPage(<AccountPage />);
  await user.click(
    await screen.findByRole("checkbox", { name: "Main: Budget exceeded" }),
  );
  await waitFor(() =>
    expect(saved).toEqual([
      { enabled: true, muted_types: ["budget_exceeded", "budget_soft"] },
    ]),
  );
});

test("viewers see their rows read-only", async () => {
  serve({ channels: [makeChannel()] });
  server.use(
    http.get("/api/me/alert-preferences", () =>
      HttpResponse.json({
        types: [{ key: "budget_exceeded", label: "Budget exceeded" }],
        workspaces: [makePreference({ role: "viewer", receives: false })],
      }),
    ),
  );
  renderPage(<AccountPage />);
  expect(await screen.findByText("Only owners get alerts")).toBeInTheDocument();
  expect(
    screen.getByRole("checkbox", { name: "Main: Budget exceeded" }),
  ).toBeDisabled();
});
