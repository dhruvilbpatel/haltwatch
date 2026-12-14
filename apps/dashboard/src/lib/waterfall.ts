import type { Run, Span } from "@/api/types";

export const VIRTUALIZE_ABOVE = 500;

export interface TreeNode {
  span: Span;
  children: TreeNode[];
  parentMissing: boolean;
}

export interface WaterfallRow {
  span: Span;
  depth: number;
  parentMissing: boolean;
  hasChildren: boolean;
}

function startOf(span: Span): number {
  return Date.parse(span.start_time);
}

function byStart(a: TreeNode, b: TreeNode): number {
  return (
    startOf(a.span) - startOf(b.span) ||
    a.span.span_id.localeCompare(b.span.span_id)
  );
}

/** Whether following parent links from this span loops back on itself. */
function inCycle(span: Span, index: Map<string, Span>): boolean {
  const seen = new Set<string>();
  let current: Span | undefined = span;
  while (current && current.parent_span_id !== null) {
    if (seen.has(current.span_id)) return true;
    seen.add(current.span_id);
    current = index.get(current.parent_span_id);
  }
  return false;
}

/**
 * Spans into a tree by parent_span_id (spec section 6.3). A span whose parent isn't in the
 * list (or whose parents loop) hangs under the earliest root, or at the top when there's no
 * root, and is marked parentMissing.
 */
export function buildTree(spans: Span[]): TreeNode[] {
  const index = new Map<string, Span>();
  for (const span of spans)
    if (!index.has(span.span_id)) index.set(span.span_id, span);
  const nodes = new Map<string, TreeNode>();
  for (const span of index.values()) {
    nodes.set(span.span_id, { span, children: [], parentMissing: false });
  }
  const roots: TreeNode[] = [];
  const orphans: TreeNode[] = [];
  for (const node of nodes.values()) {
    const parentId = node.span.parent_span_id;
    if (parentId === null) {
      roots.push(node);
      continue;
    }
    const parent = nodes.get(parentId);
    if (parent && !inCycle(node.span, index)) {
      parent.children.push(node);
    } else {
      node.parentMissing = true;
      orphans.push(node);
    }
  }
  roots.sort(byStart);
  const anchor = roots[0];
  if (anchor) anchor.children.push(...orphans);
  else roots.push(...orphans);
  for (const node of nodes.values()) node.children.sort(byStart);
  roots.sort(byStart);
  return roots;
}

export function flattenTree(
  roots: TreeNode[],
  collapsed: ReadonlySet<string>,
): WaterfallRow[] {
  const rows: WaterfallRow[] = [];
  const walk = (node: TreeNode, depth: number) => {
    rows.push({
      span: node.span,
      depth,
      parentMissing: node.parentMissing,
      hasChildren: node.children.length > 0,
    });
    if (collapsed.has(node.span.span_id)) return;
    for (const child of node.children) walk(child, depth + 1);
  };
  for (const root of roots) walk(root, 0);
  return rows;
}

export interface Bounds {
  start: number;
  end: number;
}

/** The run's time span: its start (or earliest span) to its end, or now while it runs. */
export function timelineBounds(run: Run, spans: Span[], nowMs: number): Bounds {
  let start = Date.parse(run.started_at);
  let spanEnd = start;
  for (const span of spans) {
    const spanStart = startOf(span);
    start = Math.min(start, spanStart);
    spanEnd = Math.max(spanEnd, spanStart + (span.duration_ms ?? 0));
  }
  // A finished run's end is authoritative. A running run stretches to now; a finished run
  // without an end (it should have one) stops at its latest span instead of growing forever.
  let end: number;
  if (run.ended_at) end = Date.parse(run.ended_at);
  else if (run.status === "running") end = Math.max(spanEnd, nowMs);
  else end = spanEnd;
  return { start, end: Math.max(end, start + 1) };
}

export function barPosition(
  span: Span,
  bounds: Bounds,
): { left: number; width: number } {
  const total = bounds.end - bounds.start;
  const MIN_WIDTH = 0.5;
  const left = Math.min(
    Math.max(((startOf(span) - bounds.start) / total) * 100, 0),
    100 - MIN_WIDTH,
  );
  const width = Math.max(((span.duration_ms ?? 0) / total) * 100, MIN_WIDTH);
  return { left, width: Math.min(width, 100 - left) };
}
