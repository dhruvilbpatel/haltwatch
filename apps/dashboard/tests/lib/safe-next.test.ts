import { safeNext } from "@/lib/safe-next";

test.each([
  ["/w/abc/runs?status=failed", "/w/abc/runs?status=failed"],
  ["/org/members", "/org/members"],
  [null, "/"],
  [undefined, "/"],
  ["", "/"],
  ["//evil.example/x", "/"],
  ["/\\evil.example", "/"],
  ["https://evil.example", "/"],
  ["javascript:alert(1)", "/"],
  ["evil", "/"],
  ["/login", "/"],
  ["/login?next=/x", "/"],
  ["/ok\nSet-Cookie: x", "/"],
])("safeNext(%j) = %j", (next, expected) => {
  expect(safeNext(next)).toBe(expected);
});
