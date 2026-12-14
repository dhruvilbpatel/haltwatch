import { screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { HealthDefaultsCard } from "@/components/settings/health-defaults-card";
import { makeWorkspace, WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

function serve() {
  const patched: unknown[] = [];
  server.use(
    http.patch(`/api/workspaces/${WS}`, async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      patched.push(body);
      return HttpResponse.json({ ...makeWorkspace(), ...body });
    }),
  );
  return { patched };
}

test("an owner changes only what they edited", async () => {
  const { patched } = serve();
  const { user } = renderPage(<HealthDefaultsCard workspace={makeWorkspace()} />);
  const loop = screen.getByLabelText("Identical calls before pausing");
  expect(loop).toHaveValue("5");
  await user.clear(loop);
  await user.type(loop, "8");
  await user.click(screen.getByRole("button", { name: "Save health defaults" }));
  await waitFor(() => expect(patched).toEqual([{ loop_threshold: 8 }]));
});

test("out-of-range values are caught before saving", async () => {
  const { patched } = serve();
  const { user } = renderPage(<HealthDefaultsCard workspace={makeWorkspace()} />);
  const dead = screen.getByLabelText("Mark always-on agents dead after (seconds)");
  await user.clear(dead);
  await user.type(dead, "10");
  await user.click(screen.getByRole("button", { name: "Save health defaults" }));
  expect(await screen.findByText("Enter 30 to 86400")).toBeInTheDocument();
  expect(patched).toEqual([]);
});

test("viewers see the defaults read-only", () => {
  serve();
  renderPage(<HealthDefaultsCard workspace={makeWorkspace({ role: "viewer" })} />);
  expect(screen.getByLabelText("Stuck after (minutes)")).toBeDisabled();
  expect(screen.queryByRole("button", { name: "Save health defaults" })).not.toBeInTheDocument();
});

test("a fixed value clears its old error", async () => {
  const { patched } = serve();
  const { user } = renderPage(<HealthDefaultsCard workspace={makeWorkspace()} />);
  const dead = screen.getByLabelText("Mark always-on agents dead after (seconds)");
  await user.clear(dead);
  await user.type(dead, "10");
  await user.click(screen.getByRole("button", { name: "Save health defaults" }));
  expect(await screen.findByText("Enter 30 to 86400")).toBeInTheDocument();
  await user.clear(dead);
  await user.type(dead, "120");
  await user.click(screen.getByRole("button", { name: "Save health defaults" }));
  await waitFor(() => expect(screen.queryByText("Enter 30 to 86400")).not.toBeInTheDocument());
  expect(patched).toEqual([]); // 120 is the saved value: nothing to change
});
