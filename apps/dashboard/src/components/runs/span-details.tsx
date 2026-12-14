import { Link } from "@tanstack/react-router";
import type { ReactNode } from "react";
import type { Span, SpanKind } from "@/api/types";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { formatDateTime, formatDuration, formatMoney, formatTokens } from "@/lib/format";

const CACHED_TOKEN_KEYS = [
  "gen_ai.usage.cache_read.input_tokens",
  "gen_ai.usage.cached_input_tokens",
  "llm.token_count.prompt_details.cache_read",
];
const STATUS_MESSAGE_KEY = "haltwatch.status_message";

const KIND_LABEL: Record<SpanKind, string> = {
  agent: "Agent",
  model: "Model call",
  tool: "Tool call",
  handoff: "Handoff",
  other: "Other",
};

export function cachedTokens(span: Span): number | null {
  for (const key of CACHED_TOKEN_KEYS) {
    const value = span.attributes[key];
    if (typeof value === "number") return value;
  }
  return null;
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <>
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="min-w-0 break-words">{children}</dd>
    </>
  );
}

function show(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value);
}

export function approvalChip(span: Span): string | null {
  const a = span.attributes;
  if (a["haltwatch.rule.action"] === "deny") return `Blocked by rule ${show(a["haltwatch.rule.pattern"])}`;
  const status = a["haltwatch.approval.status"];
  if (typeof status !== "string") return null;
  const waitMs = a["haltwatch.approval.wait_ms"];
  const after = typeof waitMs === "number" ? ` after ${Math.round(waitMs / 1000)} s` : "";
  if (status === "approved") return `Approved${after}`;
  if (status === "expired") return `Expired${after}`;
  if (status === "unreachable") return "Denied: Haltwatch unreachable";
  return "Denied";
}

export function SpanDetails({
  span,
  workspaceId,
  onClose,
}: {
  span: Span | null;
  workspaceId: string;
  onClose: () => void;
}) {
  const chip = span && span.kind === "tool" ? approvalChip(span) : null;
  const approvalId = span?.attributes["haltwatch.approval.id"];
  const statusMessage = span ? span.attributes[STATUS_MESSAGE_KEY] : undefined;
  const attributes = span
    ? Object.entries(span.attributes)
        .filter(([key]) => key !== STATUS_MESSAGE_KEY)
        .sort(([a], [b]) => a.localeCompare(b))
    : [];
  return (
    <Sheet open={span !== null} onOpenChange={(open) => !open && onClose()}>
      <SheetContent>
        {span && (
          <>
            <SheetHeader>
              <SheetTitle>{span.name}</SheetTitle>
              <SheetDescription>{KIND_LABEL[span.kind]}</SheetDescription>
            </SheetHeader>
            <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-2 px-4 text-sm">
              <Field label="Status">
                {span.status === "error"
                  ? `Error${typeof statusMessage === "string" ? `: ${statusMessage}` : ""}`
                  : span.status === "ok"
                    ? "OK"
                    : "Not set"}
              </Field>
              <Field label="Started">{formatDateTime(span.start_time)}</Field>
              <Field label="Duration">{formatDuration(span.duration_ms)}</Field>
              {span.model && <Field label="Model">{span.model}</Field>}
              {span.provider && <Field label="Provider">{span.provider}</Field>}
              {span.kind === "model" && (
                <>
                  <Field label="Tokens in">{formatTokens(span.tokens_in)}</Field>
                  <Field label="Tokens out">{formatTokens(span.tokens_out)}</Field>
                  <Field label="Cached input">{formatTokens(cachedTokens(span))}</Field>
                  <Field label="Cost">{span.priced ? formatMoney(span.cost_usd) : "Unpriced"}</Field>
                </>
              )}
              {span.tool_name && <Field label="Tool">{span.tool_name}</Field>}
              {chip && (
                <Field label="Approval">
                  {typeof approvalId === "string" ? (
                    <Link
                      to="/w/$workspaceId/approvals/$approvalId"
                      params={{ workspaceId, approvalId }}
                      className="underline-offset-4 hover:underline"
                    >
                      {chip}
                    </Link>
                  ) : (
                    chip
                  )}
                </Field>
              )}
              {span.tool_input_fp && (
                <Field label="Input fingerprint">
                  <code className="font-mono text-xs">{span.tool_input_fp}</code>
                </Field>
              )}
              <Field label="Span ID">
                <code className="font-mono text-xs">{span.span_id}</code>
              </Field>
            </dl>
            {attributes.length > 0 && (
              <div className="grid gap-2 px-4 pb-4">
                <h3 className="text-sm font-medium">Attributes</h3>
                <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1 rounded-md bg-muted p-3 font-mono text-xs">
                  {attributes.map(([key, value]) => (
                    <Field key={key} label={key}>
                      {show(value)}
                    </Field>
                  ))}
                </dl>
                {span.truncated && (
                  <p className="text-xs text-muted-foreground">
                    Some attributes were dropped because they were too large.
                  </p>
                )}
              </div>
            )}
          </>
        )}
      </SheetContent>
    </Sheet>
  );
}
