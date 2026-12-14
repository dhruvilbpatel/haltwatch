import { barPosition, buildTree, flattenTree, timelineBounds } from "@/lib/waterfall";
import { makeRun, makeSpan } from "../data";

const at = (seconds: number) => new Date(Date.UTC(2026, 9, 9, 12, 0, seconds)).toISOString();

function names(spans = sample()) {
  return flattenTree(buildTree(spans), new Set()).map((r) => `${"  ".repeat(r.depth)}${r.span.name}`);
}

function sample() {
  return [
    makeSpan({ span_id: "root", name: "invoke_agent", start_time: at(0), duration_ms: 10_000 }),
    makeSpan({ span_id: "tool", parent_span_id: "root", kind: "tool", name: "lookup", start_time: at(5) }),
    makeSpan({ span_id: "chat", parent_span_id: "root", kind: "model", name: "chat", start_time: at(1) }),
    makeSpan({ span_id: "deep", parent_span_id: "chat", kind: "other", name: "retry", start_time: at(2) }),
  ];
}

test("children are nested and ordered by start time", () => {
  expect(names()).toEqual(["invoke_agent", "  chat", "    retry", "  lookup"]);
});

test("a span whose parent never arrived hangs under the root, marked", () => {
  const spans = [...sample(), makeSpan({ span_id: "lost", parent_span_id: "ffff", name: "orphan", start_time: at(3) })];
  const rows = flattenTree(buildTree(spans), new Set());
  const orphan = rows.find((r) => r.span.name === "orphan")!;
  expect(orphan.depth).toBe(1);
  expect(orphan.parentMissing).toBe(true);
});

test("without any root, orphans are top level", () => {
  const spans = [
    makeSpan({ span_id: "b", parent_span_id: "x", name: "b", start_time: at(2) }),
    makeSpan({ span_id: "a", parent_span_id: "y", name: "a", start_time: at(1) }),
  ];
  expect(names(spans)).toEqual(["a", "b"]);
});

test("parent cycles can't hang the page", () => {
  const spans = [
    makeSpan({ span_id: "a", parent_span_id: "b", name: "a", start_time: at(1) }),
    makeSpan({ span_id: "b", parent_span_id: "a", name: "b", start_time: at(2) }),
    makeSpan({ span_id: "self", parent_span_id: "self", name: "self", start_time: at(3) }),
  ];
  const rows = flattenTree(buildTree(spans), new Set());
  expect(rows.map((r) => r.span.name)).toEqual(["a", "b", "self"]);
  expect(rows.every((r) => r.parentMissing)).toBe(true);
});

test("duplicate span ids keep the first", () => {
  const spans = [...sample(), makeSpan({ span_id: "chat", name: "dupe", start_time: at(9) })];
  expect(names(spans)).not.toContain("dupe");
});

test("collapsing hides descendants", () => {
  const rows = flattenTree(buildTree(sample()), new Set(["chat"]));
  expect(rows.map((r) => r.span.name)).toEqual(["invoke_agent", "chat", "lookup"]);
  expect(rows.find((r) => r.span.name === "chat")!.hasChildren).toBe(true);
});

test("bars are placed within the run, with a visible minimum", () => {
  const run = makeRun({ started_at: at(0), ended_at: at(10) });
  const spans = sample();
  const bounds = timelineBounds(run, spans, Date.parse(at(60)));
  expect(bounds).toEqual({ start: Date.parse(at(0)), end: Date.parse(at(10)) });
  const chat = spans.find((s) => s.span_id === "chat")!;
  expect(barPosition({ ...chat, duration_ms: 2000 }, bounds)).toEqual({ left: 10, width: 20 });
  expect(barPosition({ ...chat, duration_ms: 0 }, bounds).width).toBe(0.5);
});

test("a running run stretches to now", () => {
  const run = makeRun({ status: "running", started_at: at(0), ended_at: null });
  const bounds = timelineBounds(run, sample(), Date.parse(at(20)));
  expect(bounds.end).toBe(Date.parse(at(20)));
});

test("a finished run without an end stops at its last span, not now", () => {
  const run = makeRun({ status: "failed", started_at: "2026-10-09T11:59:00Z", ended_at: null });
  const span = makeSpan({ start_time: "2026-10-09T11:59:00Z", duration_ms: 4000 });
  const bounds = timelineBounds(run, [span], Date.parse("2026-10-09T13:00:00Z"));
  expect(bounds.end - bounds.start).toBe(4000);
});

test("bars never overflow the track", () => {
  const run = makeRun({ started_at: "2026-10-09T11:59:00Z", ended_at: "2026-10-09T11:59:10Z" });
  const late = makeSpan({ start_time: "2026-10-09T11:59:10Z", duration_ms: 0 });
  const bounds = timelineBounds(run, [late], 0);
  const { left, width } = barPosition(late, bounds);
  expect(left + width).toBeLessThanOrEqual(100);
});
