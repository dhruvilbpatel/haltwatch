import { screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { PricesPage } from "@/pages/prices";
import { makePrice, makeWorkspace, page, WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

const globalPrice = makePrice();
const override = makePrice({
  provider: "openai",
  model: "gpt-4o",
  input_per_mtok_usd: "2.00000000",
  scope: "workspace",
  source: "manual",
});

const STATUS = {
  last_refreshed_at: new Date(Date.now() - 3 * 3600_000).toISOString(),
  refresh_every_hours: 6,
};

function serve(role: "owner" | "viewer" = "owner") {
  const listed: URL[] = [];
  let refreshes = 0;
  let put: unknown;
  let deleted: string | undefined;
  server.use(
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace({ role }))),
    http.get(`/api/workspaces/${WS}/model-prices`, ({ request }) => {
      listed.push(new URL(request.url));
      return HttpResponse.json(page([globalPrice, override]));
    }),
    http.get(`/api/workspaces/${WS}/model-prices/status`, () => HttpResponse.json(STATUS)),
    http.post(`/api/workspaces/${WS}/model-prices/refresh`, () => {
      refreshes += 1;
      return HttpResponse.json({
        ...STATUS,
        last_refreshed_at: new Date().toISOString(),
        changed: 2,
      });
    }),
    http.put(`/api/workspaces/${WS}/model-prices/overrides`, async ({ request }) => {
      put = await request.json();
      return HttpResponse.json(makePrice({ scope: "workspace", source: "manual" }));
    }),
    http.delete(`/api/workspaces/${WS}/model-prices/overrides/:id`, ({ params }) => {
      deleted = String(params.id);
      return new HttpResponse(null, { status: 204 });
    }),
  );
  return { listed, put: () => put, deleted: () => deleted, refreshes: () => refreshes };
}

test("lists effective prices per million tokens and marks overrides", async () => {
  serve();
  renderPage(<PricesPage workspaceId={WS} />);
  const table = await screen.findByRole("table");
  const rows = within(table).getAllByRole("row").slice(1);
  expect(within(rows[0]!).getByText("gpt-4o-mini")).toBeInTheDocument();
  expect(within(rows[0]!).getByText("$0.15")).toBeInTheDocument();
  expect(within(rows[0]!).getByText("$0.60")).toBeInTheDocument();
  expect(within(rows[0]!).getByText("$0.075")).toBeInTheDocument();
  expect(within(rows[1]!).getByText("Override")).toBeInTheDocument();
});

test("the cache write column shows the rate, or a dash when there is none", async () => {
  server.use(
    http.get(`/api/workspaces/${WS}/model-prices`, () =>
      HttpResponse.json(
        page([
          makePrice({ model: "claude-x", cache_write_input_per_mtok_usd: "3.75000000" }),
          makePrice({ model: "gpt-y", cache_write_input_per_mtok_usd: null }),
        ]),
      ),
    ),
  );
  renderPage(<PricesPage workspaceId={WS} />);
  const table = await screen.findByRole("table");
  expect(within(table).getByRole("columnheader", { name: "Cache write per M" })).toBeInTheDocument();
  const rows = within(table).getAllByRole("row").slice(1);
  expect(within(rows[0]!).getByText("$3.75")).toBeInTheDocument();
  expect(within(rows[1]!).getByText("—")).toBeInTheDocument();
});

test("an override sends the cache write rate, and null when it is left empty", async () => {
  const api = serve();
  const { user } = renderPage(<PricesPage workspaceId={WS} />);
  await user.click(await screen.findByRole("button", { name: "Add override" }));
  const dialog = await screen.findByRole("dialog", { name: "Add a price override" });
  await user.type(within(dialog).getByLabelText("Provider"), "anthropic");
  await user.type(within(dialog).getByLabelText("Model"), "claude-x");
  await user.type(within(dialog).getByLabelText("Input (USD per 1M tokens)"), "3");
  await user.type(within(dialog).getByLabelText("Output (USD per 1M tokens)"), "15");
  await user.type(within(dialog).getByLabelText("Cache write per M (USD)"), "3.75");
  await user.click(within(dialog).getByRole("button", { name: "Save override" }));
  await waitFor(() =>
    expect(api.put()).toMatchObject({
      cached_input_per_mtok_usd: null,
      cache_write_input_per_mtok_usd: "3.75",
    }),
  );
});

test("a bad cache write rate is caught before sending", async () => {
  const api = serve();
  const { user } = renderPage(<PricesPage workspaceId={WS} />);
  await user.click(await screen.findByRole("button", { name: "Add override" }));
  const dialog = await screen.findByRole("dialog");
  await user.type(within(dialog).getByLabelText("Provider"), "openai");
  await user.type(within(dialog).getByLabelText("Model"), "gpt-4o");
  await user.type(within(dialog).getByLabelText("Input (USD per 1M tokens)"), "1");
  await user.type(within(dialog).getByLabelText("Output (USD per 1M tokens)"), "1");
  await user.type(within(dialog).getByLabelText("Cache write per M (USD)"), "abc");
  await user.click(within(dialog).getByRole("button", { name: "Save override" }));
  expect(await within(dialog).findByText("Enter a price like 2.5")).toBeInTheDocument();
  expect(api.put()).toBeUndefined();
});

test("owners add an override with exact decimal strings", async () => {
  const api = serve();
  const { user } = renderPage(<PricesPage workspaceId={WS} />);
  await user.click(await screen.findByRole("button", { name: "Add override" }));
  const dialog = await screen.findByRole("dialog", { name: "Add a price override" });
  expect(within(dialog).getByText(/only to spans that start after you save it/)).toBeInTheDocument();
  await user.type(within(dialog).getByLabelText("Provider"), "openai");
  await user.type(within(dialog).getByLabelText("Model"), "gpt-4o");
  await user.type(within(dialog).getByLabelText("Input (USD per 1M tokens)"), "2.5");
  await user.type(within(dialog).getByLabelText("Output (USD per 1M tokens)"), "10");
  await user.click(within(dialog).getByRole("button", { name: "Save override" }));
  await waitFor(() =>
    expect(api.put()).toEqual({
      provider: "openai",
      model: "gpt-4o",
      input_per_mtok_usd: "2.5",
      output_per_mtok_usd: "10",
      cached_input_per_mtok_usd: null,
      cache_write_input_per_mtok_usd: null,
    }),
  );
  await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
});

test("bad prices are caught before sending", async () => {
  const api = serve();
  const { user } = renderPage(<PricesPage workspaceId={WS} />);
  await user.click(await screen.findByRole("button", { name: "Add override" }));
  const dialog = await screen.findByRole("dialog");
  await user.type(within(dialog).getByLabelText("Provider"), "openai");
  await user.type(within(dialog).getByLabelText("Model"), "gpt-4o");
  await user.type(within(dialog).getByLabelText("Input (USD per 1M tokens)"), "-1");
  await user.type(within(dialog).getByLabelText("Output (USD per 1M tokens)"), "1e3");
  await user.click(within(dialog).getByRole("button", { name: "Save override" }));
  expect(await within(dialog).findAllByText("Enter a price like 2.5")).toHaveLength(2);
  expect(api.put()).toBeUndefined();
});

test("owners delete an override after confirming", async () => {
  const api = serve();
  const { user } = renderPage(<PricesPage workspaceId={WS} />);
  await user.click(await screen.findByRole("button", { name: "Delete override for openai gpt-4o" }));
  await user.click(await screen.findByRole("button", { name: "Delete override" }));
  await waitFor(() => expect(api.deleted()).toBe(override.id));
});

test("viewers can read but not change prices", async () => {
  serve("viewer");
  renderPage(<PricesPage workspaceId={WS} />);
  await screen.findByRole("table");
  expect(screen.queryByRole("button", { name: "Add override" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Delete override/ })).not.toBeInTheDocument();
});

test("search is debounced into the model filter", async () => {
  const api = serve();
  const { user } = renderPage(<PricesPage workspaceId={WS} />);
  await screen.findByRole("table");
  await user.type(screen.getByLabelText("Search models"), "gpt-4o");
  await waitFor(() =>
    expect(api.listed.at(-1)!.searchParams.get("model")).toBe("gpt-4o"),
  );
  expect(api.listed.length).toBeLessThanOrEqual(3); // not one request per keystroke
});

test("a price above 1,000,000 is refused in the form", async () => {
  const api = serve();
  const { user } = renderPage(<PricesPage workspaceId={WS} />);
  await user.click(await screen.findByRole("button", { name: "Add override" }));
  const dialog = await screen.findByRole("dialog");
  await user.type(within(dialog).getByLabelText("Provider"), "openai");
  await user.type(within(dialog).getByLabelText("Model"), "gpt-4o");
  await user.type(within(dialog).getByLabelText("Input (USD per 1M tokens)"), "1000001");
  await user.type(within(dialog).getByLabelText("Output (USD per 1M tokens)"), "1");
  await user.click(within(dialog).getByRole("button", { name: "Save override" }));
  expect(await within(dialog).findByText("At most 1,000,000")).toBeInTheDocument();
  expect(api.put()).toBeUndefined();
});

test("shows when prices were last updated", async () => {
  serve();
  renderPage(<PricesPage workspaceId={WS} />);
  expect(await screen.findByText(/last updated 3 h ago from LiteLLM/)).toBeInTheDocument();
  expect(screen.getByText(/every 6 hours/)).toBeInTheDocument();
});

test("an owner can refresh prices now", async () => {
  const api = serve();
  const { user } = renderPage(<PricesPage workspaceId={WS} />);
  await user.click(await screen.findByRole("button", { name: "Refresh now" }));
  await waitFor(() => expect(api.refreshes()).toBe(1));
  expect(await screen.findByRole("button", { name: "Refresh now" })).toBeEnabled();
});

test("a viewer sees the last update time but no refresh button", async () => {
  serve("viewer");
  renderPage(<PricesPage workspaceId={WS} />);
  expect(await screen.findByText(/last updated/)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Refresh now" })).not.toBeInTheDocument();
});
