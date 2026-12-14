import { ApiError, NetworkError } from "@/api/client";
import { errorMessage, fieldErrors } from "@/lib/errors";

function validation(message: string): ApiError {
  return new ApiError({ status: 422, code: "validation_error", message, requestId: "r", retryAfter: null });
}

test("errorMessage", () => {
  expect(errorMessage(validation("bad"))).toBe("bad");
  expect(errorMessage(new NetworkError())).toMatch(/Can't reach Haltwatch/);
  expect(errorMessage(new Error("internal detail"))).toBe("Something went wrong");
});

test("fieldErrors maps FastAPI messages onto fields", () => {
  const error = validation(
    "body.name: String should have at least 1 character; body.role: Input should be 'owner' or 'viewer'",
  );
  expect(fieldErrors(error)).toEqual({
    name: "String should have at least 1 character",
    role: "Input should be 'owner' or 'viewer'",
  });
  expect(fieldErrors(validation("The new password must be different from the current one"))).toEqual({});
  expect(fieldErrors(new NetworkError())).toEqual({});
});
