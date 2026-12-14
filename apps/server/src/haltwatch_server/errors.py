"""Application errors. The API turns each one into the standard error body."""


class AppError(Exception):
    status_code = 400
    code = "bad_request"
    default_message = "Bad request"

    def __init__(self, message: str | None = None, *, retry_after: int | None = None) -> None:
        self.message = message or self.default_message
        self.retry_after = retry_after  # seconds; sent as a Retry-After header
        super().__init__(self.message)


class UnauthorizedError(AppError):
    status_code = 401
    code = "unauthorized"
    default_message = "Authentication required"


class ForbiddenError(AppError):
    status_code = 403
    code = "forbidden"
    default_message = "You don't have permission to do that"


class PasswordChangeRequiredError(ForbiddenError):
    code = "password_change_required"
    default_message = "Change your password to continue"


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"
    default_message = "Not found"


class ConflictError(AppError):
    status_code = 409
    code = "conflict"
    default_message = "Conflict"


class RateLimitedError(AppError):
    status_code = 429
    code = "rate_limited"
    default_message = "Too many attempts; try again in a minute"


class InvalidInputError(AppError):
    status_code = 422
    code = "validation_error"
    default_message = "Invalid request"


class NotReadyError(AppError):
    status_code = 503
    code = "not_ready"
    default_message = "Service not ready"


class ApprovalDecidedError(ConflictError):
    code = "already_decided"
    default_message = "This request was already decided"


class ApprovalExpiredError(ConflictError):
    code = "approval_expired"
    default_message = "This request already expired; the agent was told no."


class AgentLimitError(ConflictError):
    code = "agent_limit_reached"
    default_message = "This workspace has reached its limit of 100 agents"


class PayloadTooLargeError(AppError):
    status_code = 413
    code = "payload_too_large"
    default_message = "Request body is too large"


class UnsupportedMediaTypeError(AppError):
    status_code = 415
    code = "unsupported_media_type"
    default_message = "Unsupported content type or encoding"


class ServiceUnavailableError(AppError):
    status_code = 503
    code = "unavailable"
    default_message = "Service temporarily unavailable; retry later"
