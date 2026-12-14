import { screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { LoginPage } from "@/pages/login";
import { makeUser } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

function loginReturns(response: Response | (() => Response)) {
  let body: unknown;
  server.use(
    http.post("/api/auth/login", async ({ request }) => {
      body = await request.json();
      return typeof response === "function" ? response() : response;
    }),
  );
  return () => body;
}

async function fill(user: ReturnType<typeof renderPage>["user"], email: string, password: string) {
  await user.type(screen.getByLabelText("Email"), email);
  await user.type(screen.getByLabelText("Password"), password);
  await user.click(screen.getByRole("button", { name: "Sign in" }));
}

test("signs in and goes to the safe next page", async () => {
  const sent = loginReturns(HttpResponse.json(makeUser()));
  const { user, router } = renderPage(<LoginPage next="/w/abc/runs?status=failed" />, {
    path: "/login",
  });
  await fill(user, "owner@example.com", "correct horse battery");
  await waitFor(() => expect(router.state.location.href).toBe("/w/abc/runs?status=failed"));
  expect(sent()).toEqual({ email: "owner@example.com", password: "correct horse battery" });
});

test("never follows an off-site next", async () => {
  loginReturns(HttpResponse.json(makeUser()));
  const { user, router } = renderPage(<LoginPage next="//evil.example/x" />, { path: "/login" });
  await fill(user, "owner@example.com", "pw");
  await waitFor(() => expect(router.state.location.pathname).toBe("/"));
});

test("a temporary password goes straight to the change page", async () => {
  loginReturns(HttpResponse.json(makeUser({ must_change_password: true })));
  const { user, router } = renderPage(<LoginPage next="/org/members" />, { path: "/login" });
  await fill(user, "new@example.com", "Temp0rary");
  await waitFor(() => expect(router.state.location.pathname).toBe("/change-password"));
});

test("wrong credentials show a message", async () => {
  loginReturns(
    HttpResponse.json(
      { error: { code: "unauthorized", message: "Wrong email or password", request_id: "r" } },
      { status: 401 },
    ),
  );
  const { user } = renderPage(<LoginPage />, { path: "/login" });
  await fill(user, "owner@example.com", "nope");
  expect(await screen.findByText("Wrong email or password")).toBeInTheDocument();
});

test("rate limiting says how long to wait", async () => {
  loginReturns(
    HttpResponse.json(
      { error: { code: "rate_limited", message: "Too many attempts", request_id: "r" } },
      { status: 429, headers: { "Retry-After": "37" } },
    ),
  );
  const { user } = renderPage(<LoginPage />, { path: "/login" });
  await fill(user, "owner@example.com", "nope");
  expect(await screen.findByText("Too many attempts, try again in 37 s")).toBeInTheDocument();
});

test("empty fields are caught before sending", async () => {
  const sent = loginReturns(HttpResponse.json(makeUser()));
  const { user } = renderPage(<LoginPage />, { path: "/login" });
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  expect(await screen.findByText("Enter your email")).toBeInTheDocument();
  expect(screen.getByText("Enter your password")).toBeInTheDocument();
  expect(sent()).toBeUndefined();
});
