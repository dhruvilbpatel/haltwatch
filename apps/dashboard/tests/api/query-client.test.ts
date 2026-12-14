import { http, HttpResponse } from "msw";
import { api, ApiError, NetworkError } from "@/api/client";
import { createQueryClient, shouldRetry } from "@/api/query-client";
import { server } from "../msw";

function apiError(status: number, code = "x"): ApiError {
  return new ApiError({ status, code, message: "m", requestId: null, retryAfter: null });
}

test("retries network errors and 503 twice, nothing else", () => {
  expect(shouldRetry(0, new NetworkError())).toBe(true);
  expect(shouldRetry(1, apiError(503))).toBe(true);
  expect(shouldRetry(2, apiError(503))).toBe(false);
  expect(shouldRetry(0, apiError(404))).toBe(false);
  expect(shouldRetry(0, apiError(500))).toBe(false);
  expect(shouldRetry(0, new Error("boom"))).toBe(false);
});

test("a 401 anywhere calls onUnauthorized", async () => {
  const handlers = { onUnauthorized: vi.fn(), onPasswordChangeRequired: vi.fn() };
  const client = createQueryClient(handlers);
  server.use(
    http.get("/api/secret", () =>
      HttpResponse.json(
        { error: { code: "unauthorized", message: "no", request_id: "r" } },
        { status: 401 },
      ),
    ),
  );
  await client
    .fetchQuery({ queryKey: ["secret"], queryFn: () => api("/api/secret"), retry: false })
    .catch(() => undefined);
  expect(handlers.onUnauthorized).toHaveBeenCalledTimes(1);
  expect(handlers.onPasswordChangeRequired).not.toHaveBeenCalled();
});

test("password_change_required calls its handler, from mutations too", async () => {
  const handlers = { onUnauthorized: vi.fn(), onPasswordChangeRequired: vi.fn() };
  const client = createQueryClient(handlers);
  const mutation = client.getMutationCache().build(client, {
    mutationFn: () => Promise.reject(apiError(403, "password_change_required")),
  });
  await mutation.execute(undefined).catch(() => undefined);
  expect(handlers.onPasswordChangeRequired).toHaveBeenCalledTimes(1);
});
