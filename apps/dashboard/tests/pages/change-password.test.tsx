import { screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { keys } from "@/api/keys";
import { ChangePasswordPage } from "@/pages/change-password";
import { makeMe, makeUser } from "../data";
import { server } from "../msw";
import { createTestQueryClient, renderPage } from "../render";

async function fill(
  user: ReturnType<typeof renderPage>["user"],
  current: string,
  next: string,
  confirm = next,
) {
  await user.type(screen.getByLabelText("Current password"), current);
  await user.type(screen.getByLabelText("New password"), next);
  await user.type(screen.getByLabelText("Confirm new password"), confirm);
  await user.click(screen.getByRole("button", { name: "Change password" }));
}

test("a forced change explains why and clears the flag before leaving", async () => {
  let sent: unknown;
  server.use(
    http.post("/api/auth/password", async ({ request }) => {
      sent = await request.json();
      return new HttpResponse(null, { status: 204 });
    }),
    http.get("/api/auth/me", () => HttpResponse.json(makeMe())),
  );
  const queryClient = createTestQueryClient();
  queryClient.setQueryData(keys.me, makeMe({ user: makeUser({ must_change_password: true }) }));
  const { user, router } = renderPage(<ChangePasswordPage forced />, {
    path: "/change-password",
    queryClient,
  });
  expect(screen.getByText(/temporary password/i)).toBeInTheDocument();
  await fill(user, "Temp0rary", "a long new password");
  await waitFor(() => expect(router.state.location.pathname).toBe("/"));
  expect(sent).toEqual({ current_password: "Temp0rary", new_password: "a long new password" });
  expect(queryClient.getQueryData<ReturnType<typeof makeMe>>(keys.me)?.user.must_change_password).toBe(
    false,
  );
});

test("validation: length, then match", async () => {
  const { user } = renderPage(<ChangePasswordPage forced={false} />, { path: "/change-password" });
  await fill(user, "old password 1", "short", "short");
  expect(await screen.findByText("Use at least 12 characters")).toBeInTheDocument();
  await user.clear(screen.getByLabelText("New password"));
  await user.clear(screen.getByLabelText("Confirm new password"));
  await user.type(screen.getByLabelText("New password"), "a long new password");
  await user.type(screen.getByLabelText("Confirm new password"), "a different one!!");
  await user.click(screen.getByRole("button", { name: "Change password" }));
  expect(await screen.findByText("The passwords don't match")).toBeInTheDocument();
});

test("the new password must differ from the current one", async () => {
  const { user } = renderPage(<ChangePasswordPage forced={false} />, { path: "/change-password" });
  await fill(user, "same long password", "same long password");
  expect(
    await screen.findByText("Choose a password different from the current one"),
  ).toBeInTheDocument();
});

test("a wrong current password is shown on that field", async () => {
  server.use(
    http.post("/api/auth/password", () =>
      HttpResponse.json(
        { error: { code: "forbidden", message: "Current password is wrong", request_id: "r" } },
        { status: 403 },
      ),
    ),
  );
  const { user } = renderPage(<ChangePasswordPage forced={false} />, { path: "/change-password" });
  await fill(user, "not it at all", "a long new password");
  expect(await screen.findByText("Current password is wrong")).toBeInTheDocument();
});
