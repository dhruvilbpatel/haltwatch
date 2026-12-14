import { render, screen, within } from "@testing-library/react";
import { ConnectionCard } from "@/components/agents/connection-card";
import { makeAgent } from "../data";

const NOW = Date.parse("2026-10-09T12:00:05Z");

test("an SDK agent on LangGraph shows its versions and limits", () => {
  render(
    <ConnectionCard
      agent={makeAgent({
        framework: "langgraph",
        framework_version: "1.2.14",
        sdk_version: "0.2.0",
        last_seen_at: "2026-10-09T12:00:00Z",
      })}
      now={NOW}
    />,
  );
  expect(screen.getByText("SDK · LangChain / LangGraph 1.2.14 (haltwatch 0.2.0)")).toBeInTheDocument();
  const limits = screen.getByRole("list", { name: "Control limits" });
  expect(within(limits).getByText(/Model calls/)).toHaveTextContent("✓ Model calls: Checked before each call");
  expect(within(limits).getByText(/Note/)).toHaveTextContent(
    "! Note: Hand-built graphs with only the callback handler: a denied tool stops the run",
  );
});

test("an OTel agent is watch only", () => {
  render(<ConnectionCard agent={makeAgent({ connection: "otel", framework: null })} now={NOW} />);
  expect(screen.getByText("OpenTelemetry")).toBeInTheDocument();
  const limits = screen.getByRole("list", { name: "Control limits" });
  expect(within(limits).getByText(/Tool calls/)).toHaveTextContent("✗ Tool calls: Watch only");
});

test("an older SDK without versions shows the label alone", () => {
  render(<ConnectionCard agent={makeAgent({ framework: "python" })} now={NOW} />);
  expect(screen.getByText("SDK · Plain Python")).toBeInTheDocument();
});

test("an unknown framework key shows the raw key and says its limits are unknown", () => {
  render(<ConnectionCard agent={makeAgent({ framework: "my-own" })} now={NOW} />);
  expect(screen.getByText("SDK · my-own")).toBeInTheDocument();
  const limits = screen.getByRole("list", { name: "Control limits" });
  expect(within(limits).getByText(/Model calls/)).toHaveTextContent("? Model calls: Unknown");
  expect(within(limits).getByText(/Note/)).toHaveTextContent("limits unknown");
});

test("an agent with no framework is shown as Plain Python", () => {
  render(<ConnectionCard agent={makeAgent({ framework: null })} now={NOW} />);
  expect(screen.getByText("SDK · Plain Python")).toBeInTheDocument();
});

test("the limits list is named by its visible heading", () => {
  render(<ConnectionCard agent={makeAgent()} now={NOW} />);
  const heading = screen.getByRole("heading", { name: "Control limits" });
  expect(screen.getByRole("list", { name: "Control limits" })).toHaveAttribute(
    "aria-labelledby",
    heading.id,
  );
  expect(heading.id).not.toBe("");
});

test("a Claude Agent SDK agent shows that model calls are checked between turns", () => {
  render(<ConnectionCard agent={makeAgent({ framework: "claude-agent" })} now={NOW} />);
  expect(screen.getByText("SDK · Claude Agent SDK")).toBeInTheDocument();
  const limits = screen.getByRole("list", { name: "Control limits" });
  expect(within(limits).getByText(/Model calls/)).toHaveTextContent(
    "! Model calls: Checked between turns; query() is also capped by the SDK's budget limit",
  );
});
