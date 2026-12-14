"""Error handlers, request IDs and the JSON-only guard for dashboard writes."""

import re
import socket
import time
import uuid
from collections.abc import Awaitable, Callable

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException as StarletteHTTPException

from haltwatch_server.api.spa import Dashboard
from haltwatch_server.errors import AppError

log = structlog.get_logger(__name__)

REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
HTTP_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    413: "payload_too_large",
    415: "unsupported_media_type",
}


def _request_id(request: Request) -> str:
    return str(getattr(request.state, "request_id", "-"))


def error_response(request: Request, status_code: int, code: str, message: str) -> JSONResponse:
    body = {"error": {"code": code, "message": message, "request_id": _request_id(request)}}
    return JSONResponse(body, status_code=status_code)


async def handle_app_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, AppError)
    response = error_response(request, exc.status_code, exc.code, exc.message)
    if exc.retry_after is not None:
        response.headers["Retry-After"] = str(exc.retry_after)
    return response


async def handle_http_exception(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, StarletteHTTPException)
    if exc.status_code == 404 and request.method in ("GET", "HEAD"):
        dashboard: Dashboard | None = getattr(request.app.state, "dashboard", None)
        if dashboard is not None:
            served = dashboard.response(request.url.path)
            if served is not None:
                return served
        if request.url.path == "/":
            return error_response(request, 404, "not_found", "Dashboard not built")
    code = HTTP_CODES.get(exc.status_code, "http_error")
    return error_response(request, exc.status_code, code, str(exc.detail))


async def handle_validation_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, RequestValidationError)
    problems = [
        f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()
    ]
    return error_response(request, 422, "validation_error", "; ".join(problems))


async def handle_unexpected(request: Request, exc: Exception) -> Response:
    request_id = _request_id(request)
    log.error("unhandled_error", path=request.url.path, request_id=request_id, exc_info=exc)
    response = error_response(request, 500, "internal_error", "Internal server error")
    response.headers["X-Request-ID"] = request_id
    return response


# Postgres error codes that mean "try again later": query cancelled (statement timeout),
# server shutting down, too many connections, connection failures, deadlock and
# serialization failure (both are safe to retry).
UNAVAILABLE_SQLSTATES = frozenset(
    {
        "23514",  # no partition for the row yet: the maintenance job catches up
        "40001",
        "40P01",
        "57014",
        "57P01",
        "57P02",
        "57P03",
        "53300",
        "08000",
        "08001",
        "08003",
        "08004",
        "08006",
    }
)


CONNECTION_ERRORS = (ConnectionError, TimeoutError, socket.gaierror)


def _is_connection_error(exc: BaseException) -> bool:
    return isinstance(exc, (*CONNECTION_ERRORS, PoolTimeoutError))


def is_unavailable(exc: BaseException) -> bool:
    """Whether a database error means "retry later" rather than a bug."""
    if _is_connection_error(exc):  # can't connect, timed out, DNS, or the pool is exhausted
        return True
    if not isinstance(exc, DBAPIError):
        return False
    if exc.connection_invalidated or isinstance(exc, (OperationalError, InterfaceError)):
        return True
    cause: BaseException | None = exc.orig
    while cause is not None:
        if _is_connection_error(cause) or getattr(cause, "sqlstate", None) in UNAVAILABLE_SQLSTATES:
            return True
        cause = cause.__cause__
    return False


async def handle_database_error(request: Request, exc: Exception) -> Response:
    if not is_unavailable(exc):
        return await handle_unexpected(request, exc)
    log.warning(
        "database_unavailable",
        path=request.url.path,
        request_id=_request_id(request),
        error=type(exc).__name__,
        exc_info=exc,
    )
    response = error_response(
        request, 503, "unavailable", "Service temporarily unavailable; retry later"
    )
    # The control endpoints are polled by the SDK, which should retry sooner.
    control = request.url.path == "/v1/control" or request.url.path.startswith("/v1/control/")
    response.headers["Retry-After"] = "2" if control else "5"
    response.headers["X-Request-ID"] = _request_id(request)
    return response


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, handle_app_error)
    app.add_exception_handler(StarletteHTTPException, handle_http_exception)
    app.add_exception_handler(RequestValidationError, handle_validation_error)
    app.add_exception_handler(DBAPIError, handle_database_error)
    for error_type in (*CONNECTION_ERRORS, PoolTimeoutError):
        app.add_exception_handler(error_type, handle_database_error)
    app.add_exception_handler(Exception, handle_unexpected)


def install_middleware(app: FastAPI) -> None:
    @app.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        incoming = request.headers.get("x-request-id", "")
        request_id = incoming if REQUEST_ID_PATTERN.match(incoming) else uuid.uuid4().hex
        started = time.perf_counter()
        request.state.request_id = request_id
        structlog.contextvars.bind_contextvars(request_id=request_id)

        def log_request(status: int) -> None:
            # One JSON line per request, with its ID (the path only: no query string).
            log.info(
                "request",
                request_id=request_id,
                method=request.method,
                path=request.url.path,
                status=status,
                duration_ms=round((time.perf_counter() - started) * 1000, 1),
            )

        try:
            if _needs_json(request) and not _is_json(request):
                response: Response = error_response(
                    request,
                    415,
                    "unsupported_media_type",
                    "Requests that change data must send Content-Type: application/json",
                )
            else:
                response = await call_next(request)
        except Exception:
            # An unhandled error reaches the 500 handler (ServerErrorMiddleware), outside this
            # middleware: its request line is written here, as the 500 it becomes.
            log_request(500)
            raise
        else:
            log_request(response.status_code)
        finally:
            structlog.contextvars.unbind_contextvars("request_id")
        response.headers["X-Request-ID"] = request_id
        return response


def _needs_json(request: Request) -> bool:
    return request.method in UNSAFE_METHODS and request.url.path.startswith("/api/")


def _is_json(request: Request) -> bool:
    content_type = request.headers.get("content-type", "")
    return content_type.split(";")[0].strip().lower() == "application/json"
