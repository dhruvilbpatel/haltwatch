import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ApiError } from "@/api/client";
import { QueryError } from "@/components/common/query-error";

test("shows the message, the request id and a retry button", async () => {
  const onRetry = vi.fn();
  const error = new ApiError({
    status: 503,
    code: "unavailable",
    message: "Service temporarily unavailable; retry later",
    requestId: "req-42",
    retryAfter: 5,
  });
  render(<QueryError error={error} onRetry={onRetry} />);
  expect(screen.getByText("Service temporarily unavailable; retry later")).toBeInTheDocument();
  expect(screen.getByText("Request ID: req-42")).toBeInTheDocument();
  await userEvent.setup().click(screen.getByRole("button", { name: "Try again" }));
  expect(onRetry).toHaveBeenCalled();
});

test("hides internal messages from unexpected errors", () => {
  render(<QueryError error={new Error("stack trace detail")} />);
  expect(screen.getByText("Something went wrong")).toBeInTheDocument();
  expect(screen.queryByText("stack trace detail")).not.toBeInTheDocument();
});
