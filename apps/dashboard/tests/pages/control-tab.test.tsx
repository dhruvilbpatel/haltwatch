import { screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { toast } from "sonner";
import type { Fx, Workspace } from "@/api/types";
import { ControlTab } from "@/pages/settings/control-tab";
import { makeFx, makeWorkspace, WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

function serve(fx: Fx, workspace: Workspace = makeWorkspace()) {
  const patches: unknown[] = [];
  server.use(
    http.get(`/api/workspaces/${WS}/fx`, () => HttpResponse.json(fx)),
    http.patch(`/api/workspaces/${WS}`, async ({ request }) => {
      patches.push(await request.json());
      return HttpResponse.json(workspace);
    }),
  );
  return patches;
}

function refuse(status: number, code: string, message: string) {
  server.use(
    http.patch(`/api/workspaces/${WS}`, () =>
      HttpResponse.json({ error: { code, message, request_id: "r" } }, { status }),
    ),
  );
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-10-09T15:00:00Z"));
});

test("shows the rate, where it came from and how old it is", async () => {
  serve(makeFx());
  renderPage(<ControlTab workspace={makeWorkspace()} />);
  expect(await screen.findByText("1 USD = 88.712 INR")).toBeInTheDocument();
  expect(screen.getByText(/ECB reference rate, updated 9 h ago/)).toBeInTheDocument();
});

test("warns about a stale rate", async () => {
  serve(makeFx({ source: "bundled", stale: true }));
  renderPage(<ControlTab workspace={makeWorkspace()} />);
  expect(await screen.findByText(/more than 7 days old/)).toBeInTheDocument();
});

test("an owner sets and clears an override and a lease cap", async () => {
  const patches = serve(makeFx({ source: "override", rate_per_usd: "84.50000000" }));
  const { user } = renderPage(
    <ControlTab workspace={makeWorkspace({ fx_override_per_usd: "84.50000000" })} />,
  );
  const rate = await screen.findByLabelText("Your rate (INR per 1 USD)");
  await user.clear(rate);
  await user.type(rate, "85.1");
  await user.click(screen.getByRole("button", { name: "Save rate" }));
  await user.click(screen.getByRole("button", { name: "Use the fetched rate" }));
  await user.type(screen.getByLabelText("Largest lease (INR)"), "25");
  await user.click(screen.getByRole("button", { name: "Save lease cap" }));
  await waitFor(() =>
    expect(patches).toEqual([
      { fx_override_per_usd: "85.1" },
      { fx_override_per_usd: null },
      { lease_cap: "25" },
    ]),
  );
});

test("currency is locked while budgets exist", async () => {
  serve(makeFx({ has_budgets: true }));
  renderPage(<ControlTab workspace={makeWorkspace()} />);
  expect(await screen.findByLabelText("Currency")).toBeDisabled();
  expect(
    screen.getByText("Delete this workspace's budgets to change its currency."),
  ).toBeInTheDocument();
});

test("viewers read but can't change anything", async () => {
  serve(makeFx());
  renderPage(<ControlTab workspace={makeWorkspace({ role: "viewer" })} />);
  await screen.findByText("1 USD = 88.712 INR");
  expect(screen.queryByRole("button", { name: "Save rate" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Save lease cap" })).not.toBeInTheDocument();
  expect(screen.getByLabelText("Currency")).toBeDisabled();
  expect(screen.getByLabelText("Largest lease (INR)")).toBeDisabled();
});

test("an owner changes the currency", async () => {
  const patches = serve(makeFx());
  const { user } = renderPage(<ControlTab workspace={makeWorkspace()} />);
  await user.selectOptions(await screen.findByLabelText("Currency"), "USD");
  await user.click(screen.getByRole("button", { name: "Save currency" }));
  await waitFor(() => expect(patches).toEqual([{ currency: "USD" }]));
});

test("changing the currency shows the cleared rate and lease cap", async () => {
  let fxCalls = 0;
  server.use(
    http.get(`/api/workspaces/${WS}/fx`, () => {
      fxCalls += 1;
      return HttpResponse.json(makeFx({ source: "override", rate_per_usd: "83.00000000" }));
    }),
    http.patch(`/api/workspaces/${WS}`, () =>
      HttpResponse.json(makeWorkspace({ currency: "EUR" })),
    ),
  );
  const { user } = renderPage(
    <ControlTab
      workspace={makeWorkspace({ fx_override_per_usd: "83.00000000", lease_cap: "10.00" })}
    />,
  );
  const rate = await screen.findByLabelText("Your rate (INR per 1 USD)");
  const cap = screen.getByLabelText("Largest lease (INR)");
  expect(rate).toHaveValue("83");
  expect(cap).toHaveValue("10");
  await user.selectOptions(screen.getByLabelText("Currency"), "EUR");
  await user.click(screen.getByRole("button", { name: "Save currency" }));
  await waitFor(() => expect(cap).toHaveValue(""));
  expect(rate).toHaveValue("");
  await waitFor(() => expect(fxCalls).toBe(2)); // the rate is fetched again
});

test("the server's refusal to change currency is shown to the user", async () => {
  serve(makeFx());
  refuse(409, "conflict", "Delete this workspace's budgets before changing its currency");
  const error = vi.spyOn(toast, "error").mockImplementation(() => "");
  const { user } = renderPage(<ControlTab workspace={makeWorkspace()} />);
  await user.selectOptions(await screen.findByLabelText("Currency"), "USD");
  await user.click(screen.getByRole("button", { name: "Save currency" }));
  await waitFor(() =>
    expect(error).toHaveBeenCalledWith(
      "Delete this workspace's budgets before changing its currency",
      expect.anything(),
    ),
  );
});

test("server field errors show under the lease cap and the rate", async () => {
  serve(makeFx());
  refuse(422, "validation_error", "body.lease_cap: Must be greater than 0");
  const { user } = renderPage(<ControlTab workspace={makeWorkspace()} />);
  await user.type(await screen.findByLabelText("Largest lease (INR)"), "5");
  await user.click(screen.getByRole("button", { name: "Save lease cap" }));
  expect(await screen.findByText("Must be greater than 0")).toBeInTheDocument();

  refuse(422, "validation_error", "body.fx_override_per_usd: Must be greater than 0");
  await user.type(screen.getByLabelText("Your rate (INR per 1 USD)"), "7");
  await user.click(screen.getByRole("button", { name: "Save rate" }));
  expect(await screen.findAllByText("Must be greater than 0")).toHaveLength(2);
});

test("a zero lease cap is refused before sending", async () => {
  const patches = serve(makeFx());
  const { user } = renderPage(<ControlTab workspace={makeWorkspace()} />);
  await user.type(await screen.findByLabelText("Largest lease (INR)"), "0");
  await user.click(screen.getByRole("button", { name: "Save lease cap" }));
  expect(await screen.findByText("Enter an amount above zero, like 10")).toBeInTheDocument();
  expect(patches).toEqual([]);
});
