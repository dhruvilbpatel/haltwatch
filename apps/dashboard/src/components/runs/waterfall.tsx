import { useVirtualizer } from "@tanstack/react-virtual";
import { ChevronDownIcon, ChevronRightIcon } from "lucide-react";
import { type CSSProperties, useMemo, useRef, useState } from "react";
import type { Run, Span, SpanKind } from "@/api/types";
import { formatDuration } from "@/lib/format";
import { useNow } from "@/lib/use-now";
import { cn } from "@/lib/utils";
import {
  barPosition,
  type Bounds,
  buildTree,
  flattenTree,
  timelineBounds,
  VIRTUALIZE_ABOVE,
  type WaterfallRow,
} from "@/lib/waterfall";

const ROW_HEIGHT = 32;

export const KIND_DOT: Record<SpanKind, string> = {
  agent: "bg-kind-agent",
  model: "bg-kind-model",
  tool: "bg-kind-tool",
  handoff: "bg-kind-other",
  other: "bg-kind-other",
};

function Row({
  row,
  subAgent,
  runEnded,
  bounds,
  collapsed,
  selected,
  onToggle,
  onSelect,
  style,
}: {
  row: WaterfallRow;
  subAgent: string | null;
  runEnded: boolean;
  bounds: Bounds;
  collapsed: boolean;
  selected: boolean;
  onToggle: (spanId: string) => void;
  onSelect: (span: Span) => void;
  style?: CSSProperties;
}) {
  const { span } = row;
  const position = barPosition(span, bounds);
  return (
    <li
      style={{ height: ROW_HEIGHT, ...style }}
      className={cn(
        "grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)] items-center border-b text-sm last:border-b-0",
        selected && "bg-muted",
      )}
    >
      <div className="flex min-w-0 items-center gap-1.5 pr-2" style={{ paddingLeft: 8 + row.depth * 16 }}>
        {row.hasChildren ? (
          <button
            type="button"
            className="rounded-sm text-muted-foreground hover:text-foreground"
            aria-label={`${collapsed ? "Expand" : "Collapse"} ${span.name}`}
            onClick={() => onToggle(span.span_id)}
          >
            {collapsed ? <ChevronRightIcon className="size-4" /> : <ChevronDownIcon className="size-4" />}
          </button>
        ) : (
          <span className="size-4 shrink-0" />
        )}
        <span aria-hidden className={cn("size-2 shrink-0 rounded-full", KIND_DOT[span.kind])} />
        <button
          type="button"
          data-span
          aria-pressed={selected}
          className="truncate text-left hover:underline"
          onClick={() => onSelect(span)}
        >
          {span.name}
        </button>
        {subAgent && (
          <span
            title="Framework agent"
            className="shrink-0 rounded-sm bg-muted px-1 text-xs text-muted-foreground"
          >
            {subAgent}
          </span>
        )}
        {span.status === "error" && <span className="shrink-0 text-xs text-destructive">error</span>}
        {/* The SDK exports a span when it closes, so while the run is live its open parents
            (the root among them) have not arrived yet: only an ended run's gap is real. */}
        {row.parentMissing && runEnded && (
          <span className="shrink-0 text-xs text-muted-foreground">(parent missing)</span>
        )}
      </div>
      <div className="relative h-full border-l">
        <div
          className={cn("absolute top-1/2 h-3 -translate-y-1/2 rounded-sm opacity-80", KIND_DOT[span.kind])}
          style={{ left: `${position.left}%`, width: `${position.width}%` }}
          title={formatDuration(span.duration_ms)}
        />
      </div>
    </li>
  );
}

export function Waterfall({
  run,
  spans,
  selectedId,
  onSelect,
}: {
  run: Run;
  spans: Span[];
  selectedId: string | null;
  onSelect: (span: Span) => void;
}) {
  const now = useNow();
  const tree = useMemo(() => buildTree(spans), [spans]);
  const rootAgent = useMemo(() => {
    const name = spans.find((s) => s.parent_span_id === null)?.attributes["gen_ai.agent.name"];
    return typeof name === "string" ? name : null;
  }, [spans]);
  // Until the root span arrives there is no agent to compare with, so no span is marked.
  const subAgentOf = (span: Span): string | null => {
    const name = span.attributes["gen_ai.agent.name"];
    if (rootAgent === null || span.kind === "agent" || typeof name !== "string") return null;
    return name !== rootAgent ? name : null;
  };
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(() => new Set());
  const rows = useMemo(() => flattenTree(tree, collapsed), [tree, collapsed]);
  const bounds = timelineBounds(run, spans, now);
  const parentRef = useRef<HTMLDivElement>(null);
  const virtual = rows.length > VIRTUALIZE_ABOVE;
  const virtualizer = useVirtualizer({
    count: virtual ? rows.length : 0,
    getScrollElement: () => parentRef.current,
    estimateSize: () => ROW_HEIGHT,
    overscan: 20,
  });

  const toggle = (spanId: string) =>
    setCollapsed((previous) => {
      const next = new Set(previous);
      if (next.has(spanId)) next.delete(spanId);
      else next.add(spanId);
      return next;
    });

  const render = (row: WaterfallRow, style?: CSSProperties) => (
    <Row
      key={row.span.span_id}
      row={row}
      subAgent={subAgentOf(row.span)}
      runEnded={run.ended_at !== null}
      bounds={bounds}
      collapsed={collapsed.has(row.span.span_id)}
      selected={row.span.span_id === selectedId}
      onToggle={toggle}
      onSelect={onSelect}
      style={style}
    />
  );

  if (rows.length === 0) {
    return <p className="text-sm text-muted-foreground">No spans have arrived for this run yet.</p>;
  }
  if (!virtual) {
    return (
      <ul aria-label="Span timeline" className="rounded-md border">
        {rows.map((row) => render(row))}
      </ul>
    );
  }
  return (
    <div ref={parentRef} className="h-[600px] overflow-auto rounded-md border">
      <ul aria-label="Span timeline" className="relative" style={{ height: virtualizer.getTotalSize() }}>
        {virtualizer.getVirtualItems().map((item) => {
          const row = rows[item.index];
          return row
            ? render(row, { position: "absolute", top: 0, left: 0, right: 0, transform: `translateY(${item.start}px)` })
            : null;
        })}
      </ul>
    </div>
  );
}
