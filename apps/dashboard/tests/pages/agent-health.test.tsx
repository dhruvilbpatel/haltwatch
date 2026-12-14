import { screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { toast } from "sonner";
import type { Agent } from "@/api/types";
import { HealthCard } from "@/components/agents/health-card";
import { makeAgent, WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

const DEFAULTS = { dead_after_s: 120, stuck_after_min: 10, loop_threshold: 5 };

function serve(agent: Agent) {
  const patched: unknown[] = [];
  server.use(
    http.patch(`/api/workspaces/${WS}/agents/${agent.id}/health`, async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      patched.push(body);
      return HttpResponse.json({ ...agent, ...body });
    }),
    http.post(`/api/workspaces/${WS}/cron-preview`, async ({ request }) => {
      const { schedule } = (await request.json()) as { schedule: string };
      if (schedule.split(" ").length !== 5) {
        return HttpResponse.json(
          {
            error: {
              code: "validation_error",
              message: "body.schedule: Enter a cron expression with 5 fields, like 0 * * * *",
              request_id: "r",
            },
          },
          { status: 422 },
        );
      }
      return HttpResponse.json({
        next_runs: ["2026-10-09T13:00:00Z", "2026-10-09T14:00:00Z", "2026-10-09T15:00:00Z"],
      });
    }),
  );
  return { patched };
}

function renderCard(agent: Agent, canWrite = true) {
  return renderPage(
    <HealthCard workspaceId={WS} agent={agent} defaults={DEFAULTS} canWrite={canWrite} />,
  );
}

test("an owner makes an agent always on with its own dead-after", async () => {
  const agent = makeAgent();
  const { patched } = serve(agent);
  const { user } = renderCard(agent);
  await user.click(screen.getByRole("radio", { name: /Always on/ }));
  const deadAfter = screen.getByLabelText("Mark dead after (seconds)");
  expect(deadAfter).toHaveAttribute("placeholder", "Workspace default (120)");
  await user.type(deadAfter, "300");
  await user.click(screen.getByRole("button", { name: "Save health settings" }));
  await waitFor(() => expect(patched).toHaveLength(1));
  expect(patched[0]).toEqual({ lifecycle: "always_on", dead_after_s: 300 });
});

test("a schedule previews its next runs in UTC", async () => {
  const agent = makeAgent();
  const { patched } = serve(agent);
  const { user } = renderCard(agent);
  await user.click(screen.getByRole("radio", { name: /Scheduled/ }));
  await user.type(screen.getByLabelText("Schedule (cron, UTC)"), "0 * * * *");
  expect(await screen.findByText("2026-10-09 13:00 UTC")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Save health settings" }));
  await waitFor(() => expect(patched).toHaveLength(1));
  expect(patched[0]).toEqual({ lifecycle: "scheduled", schedule: "0 * * * *" });
});

test("a bad schedule shows the server's message", async () => {
  const agent = makeAgent({ lifecycle: "scheduled" });
  serve(agent);
  const { user } = renderCard(agent);
  await user.type(screen.getByLabelText("Schedule (cron, UTC)"), "0 0 * *");
  expect(await screen.findByText(/Enter a cron expression with 5 fields/)).toBeInTheDocument();
});

test("loop detection can be turned off", async () => {
  const agent = makeAgent();
  const { patched } = serve(agent);
  const { user } = renderCard(agent);
  await user.click(screen.getByRole("checkbox", { name: "Detect loops" }));
  expect(screen.queryByLabelText("Identical calls before pausing")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Save health settings" }));
  await waitFor(() => expect(patched).toEqual([{ loop_threshold: 0 }]));
});

test("use default clears an override", async () => {
  const agent = makeAgent({
    health_settings: {
      ...makeAgent().health_settings,
      stuck_after_min: 30,
      overrides: { dead_after_s: null, stuck_after_min: 30, loop_threshold: null },
    },
  });
  const { patched } = serve(agent);
  const { user } = renderCard(agent);
  expect(screen.getByLabelText("Stuck after (minutes)")).toHaveValue("30");
  await user.click(screen.getByRole("button", { name: "Use default stuck after" }));
  await user.click(screen.getByRole("button", { name: "Save health settings" }));
  await waitFor(() => expect(patched).toEqual([{ stuck_after_min: null }]));
});

test("a non-number is caught before saving", async () => {
  const agent = makeAgent();
  const { patched } = serve(agent);
  const { user } = renderCard(agent);
  await user.type(screen.getByLabelText("Stuck after (minutes)"), "ten");
  await user.click(screen.getByRole("button", { name: "Save health settings" }));
  expect(await screen.findByText("Enter a whole number")).toBeInTheDocument();
  expect(patched).toEqual([]);
});

test("viewers see the settings but can't change them", () => {
  const agent = makeAgent({ lifecycle: "always_on" });
  serve(agent);
  renderCard(agent, false);
  expect(screen.getByRole("radio", { name: /Always on/ })).toBeChecked();
  expect(screen.getByRole("radio", { name: /Always on/ })).toBeDisabled();
  expect(screen.queryByRole("button", { name: "Save health settings" })).not.toBeInTheDocument();
});

test("an unreadable saved schedule is flagged", () => {
  const agent = makeAgent({
    lifecycle: "scheduled",
    health_settings: { ...makeAgent().health_settings, schedule: "x", schedule_valid: false },
  });
  serve(agent);
  renderCard(agent);
  expect(screen.getByText("This schedule can't be read. Enter it again.")).toBeInTheDocument();
});

test("a server error for a field not on screen falls back to a toast", async () => {
  const agent = makeAgent();
  server.use(
    http.patch(`/api/workspaces/${WS}/agents/${agent.id}/health`, () =>
      HttpResponse.json(
        {
          error: {
            code: "validation_error",
            message: "body.schedule: Enter a cron expression with 5 fields, like 0 * * * *",
            request_id: "r",
          },
        },
        { status: 422 },
      ),
    ),
  );
  const error = vi.spyOn(toast, "error").mockImplementation(() => "");
  const { user } = renderCard(agent);
  await user.click(screen.getByRole("radio", { name: /Always on/ }));
  await user.click(screen.getByRole("button", { name: "Save health settings" }));
  await waitFor(() =>
    expect(error).toHaveBeenCalledWith(
      "body.schedule: Enter a cron expression with 5 fields, like 0 * * * *",
      expect.anything(),
    ),
  );
});
