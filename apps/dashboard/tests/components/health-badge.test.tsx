import { render, screen } from "@testing-library/react";
import { HealthBadge } from "@/components/agents/agent-badges";

const NOW_MS = Date.parse("2026-10-09T12:00:00Z");

test.each([
  ["healthy", "Healthy"],
  ["stuck", "Stuck"],
  ["dead", "Dead"],
  ["stopped", "Stopped"],
  ["unknown", "Unknown"],
] as const)("%s reads as %s, with words and not only color", (health, label) => {
  render(<HealthBadge health={health} lastSeenAt="2026-10-09T11:59:48Z" now={NOW_MS} />);
  const badge = screen.getByText(label);
  expect(badge.closest("[title]")).toHaveAttribute("title", "Last seen 12 s ago");
});

test("an agent that never connected says so", () => {
  render(<HealthBadge health="unknown" lastSeenAt={null} now={NOW_MS} />);
  expect(screen.getByText("Unknown").closest("[title]")).toHaveAttribute(
    "title",
    "Never connected",
  );
});
