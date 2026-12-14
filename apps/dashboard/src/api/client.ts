/** The one way the dashboard talks to the API: same origin, cookie session, JSON only. */

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly requestId: string | null;
  readonly retryAfter: number | null;

  constructor(init: {
    status: number;
    code: string;
    message: string;
    requestId: string | null;
    retryAfter: number | null;
  }) {
    super(init.message);
    this.name = "ApiError";
    this.status = init.status;
    this.code = init.code;
    this.requestId = init.requestId;
    this.retryAfter = init.retryAfter;
  }
}

export class NetworkError extends Error {
  constructor(message = "Can't reach Haltwatch. Check your connection and try again.") {
    super(message);
    this.name = "NetworkError";
  }
}

type QueryValue = string | number | boolean | null | undefined;
export type Query = Record<string, QueryValue>;

export interface RequestOptions {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  body?: unknown;
  query?: Query;
}

interface ErrorBody {
  error: { code: string; message: string; request_id: string };
}

function isErrorBody(data: unknown): data is ErrorBody {
  if (typeof data !== "object" || data === null || !("error" in data)) return false;
  const error = (data as { error: unknown }).error;
  return typeof error === "object" && error !== null && "message" in error;
}

export function buildUrl(path: string, query?: Query): string {
  const url = new URL(path, window.location.origin);
  for (const [key, value] of Object.entries(query ?? {})) {
    if (value === undefined || value === null || value === "") continue;
    url.searchParams.set(key, String(value));
  }
  return url.toString();
}

function parseJson(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

function toApiError(response: Response, data: unknown): ApiError {
  const body = isErrorBody(data) ? data.error : undefined;
  const retry = Number.parseInt(response.headers.get("Retry-After") ?? "", 10);
  return new ApiError({
    status: response.status,
    code: body?.code ?? `http_${response.status}`,
    message: body?.message ?? (response.statusText || `Request failed (${response.status})`),
    requestId: body?.request_id ?? response.headers.get("X-Request-ID"),
    retryAfter: Number.isFinite(retry) ? retry : null,
  });
}

export async function api<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = options.method ?? "GET";
  const headers: Record<string, string> = { Accept: "application/json" };
  let body: string | undefined;
  if (method !== "GET") {
    // The server refuses writes without this header (its CSRF guard), body or not.
    headers["Content-Type"] = "application/json";
    if (options.body !== undefined) body = JSON.stringify(options.body);
  }
  let response: Response;
  try {
    response = await fetch(buildUrl(path, options.query), {
      method,
      headers,
      body,
      credentials: "same-origin",
    });
  } catch {
    throw new NetworkError();
  }
  const text = response.status === 204 ? "" : await response.text();
  const data = text ? parseJson(text) : undefined;
  if (!response.ok) throw toApiError(response, data);
  return data as T;
}
