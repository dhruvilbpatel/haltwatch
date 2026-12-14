import { toast } from "sonner";
import { ApiError, NetworkError } from "@/api/client";

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError || error instanceof NetworkError) return error.message;
  return "Something went wrong";
}

/** A toast with the server's message and, when there is one, the request ID for support. */
export function showError(error: unknown): void {
  const requestId = error instanceof ApiError ? error.requestId : null;
  toast.error(errorMessage(error), {
    description: requestId ? `Request ID: ${requestId}` : undefined,
  });
}

/** FastAPI's 422 message is "body.field: problem; body.other: problem". */
export function fieldErrors(error: unknown): Record<string, string> {
  if (!(error instanceof ApiError) || error.status !== 422) return {};
  const fields: Record<string, string> = {};
  for (const part of error.message.split("; ")) {
    const match = /^body\.([^.:]+)[^:]*: (.+)$/.exec(part);
    if (match?.[1] && match[2] && !(match[1] in fields)) fields[match[1]] = match[2];
  }
  return fields;
}
