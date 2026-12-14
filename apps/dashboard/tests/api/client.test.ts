import { http, HttpResponse } from "msw";
import { api, ApiError, buildUrl, NetworkError } from "@/api/client";
import { server } from "../msw";

test("buildUrl drops empty query values", () => {
  const url = new URL(buildUrl("/api/x", { a: "1", b: undefined, c: null, d: "", e: 0 }));
  expect(url.pathname).toBe("/api/x");
  expect([...url.searchParams.entries()]).toEqual([
    ["a", "1"],
    ["e", "0"],
  ]);
});

test("GET returns parsed JSON", async () => {
  server.use(http.get("/api/thing", () => HttpResponse.json({ ok: true })));
  await expect(api<{ ok: boolean }>("/api/thing")).resolves.toEqual({ ok: true });
});

test("writes always send JSON content type, even without a body", async () => {
  let seen: { type: string | null; body: string } | undefined;
  server.use(
    http.post("/api/archive", async ({ request }) => {
      seen = { type: request.headers.get("content-type"), body: await request.text() };
      return new HttpResponse(null, { status: 204 });
    }),
  );
  await expect(api("/api/archive", { method: "POST" })).resolves.toBeUndefined();
  expect(seen).toEqual({ type: "application/json", body: "" });
});

test("bodies are JSON encoded", async () => {
  let received: unknown;
  server.use(
    http.put("/api/role", async ({ request }) => {
      received = await request.json();
      return HttpResponse.json({});
    }),
  );
  await api("/api/role", { method: "PUT", body: { role: "viewer" } });
  expect(received).toEqual({ role: "viewer" });
});

test("server errors become ApiError with code, request id and Retry-After", async () => {
  server.use(
    http.post("/api/auth/login", () =>
      HttpResponse.json(
        { error: { code: "rate_limited", message: "Too many attempts", request_id: "req-1" } },
        { status: 429, headers: { "Retry-After": "42" } },
      ),
    ),
  );
  const error = await api("/api/auth/login", { method: "POST", body: {} }).catch((e) => e);
  expect(error).toBeInstanceOf(ApiError);
  expect(error).toMatchObject({
    status: 429,
    code: "rate_limited",
    message: "Too many attempts",
    requestId: "req-1",
    retryAfter: 42,
  });
});

test("non-JSON errors still become ApiError", async () => {
  server.use(
    http.get("/api/broken", () =>
      new HttpResponse("<html>bad gateway</html>", {
        status: 502,
        statusText: "Bad Gateway",
        headers: { "X-Request-ID": "edge-9" },
      }),
    ),
  );
  const error = await api("/api/broken").catch((e) => e);
  expect(error).toMatchObject({
    status: 502,
    code: "http_502",
    message: "Bad Gateway",
    requestId: "edge-9",
    retryAfter: null,
  });
});

test("a failed connection is a NetworkError", async () => {
  server.use(http.get("/api/offline", () => HttpResponse.error()));
  await expect(api("/api/offline")).rejects.toBeInstanceOf(NetworkError);
});
