import { render, screen } from "@testing-library/react";
import { Waterfall } from "@/components/runs/waterfall";
import { makeRun, makeSpan } from "../data";

const at = (seconds: number) => new Date(Date.UTC(2026, 9, 9, 12, 0, seconds)).toISOString();

// The SDK exports a span when it closes, so while a run is live its root (and other open
// parents) have not arrived yet: every child would look orphaned.
function childrenWithoutTheirParent() {
  return [
    makeSpan({ span_id: "chat", parent_span_id: "root", kind: "model", name: "chat", start_time: at(1) }),
    makeSpan({ span_id: "tool", parent_span_id: "root", kind: "tool", name: "lookup", start_time: at(2) }),
  ];
}

test("a live run does not mark spans whose parent is still open", () => {
  const run = makeRun({ status: "running", started_at: at(0), ended_at: null });
  render(<Waterfall run={run} spans={childrenWithoutTheirParent()} selectedId={null} onSelect={() => {}} />);
  expect(screen.getByRole("button", { name: "chat" })).toBeInTheDocument();
  expect(screen.queryByText("(parent missing)")).not.toBeInTheDocument();
});

test("an ended run marks a span whose parent never arrived", () => {
  const run = makeRun({ status: "succeeded", started_at: at(0), ended_at: at(10) });
  const spans = [
    makeSpan({ span_id: "root", name: "invoke_agent", start_time: at(0) }),
    makeSpan({ span_id: "lost", parent_span_id: "ffff", kind: "tool", name: "orphan", start_time: at(3) }),
  ];
  render(<Waterfall run={run} spans={spans} selectedId={null} onSelect={() => {}} />);
  expect(screen.getAllByText("(parent missing)")).toHaveLength(1);
});
