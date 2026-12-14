"""While a user must change their password, only these session routes work."""

from fastapi import Request

from haltwatch_server.db.models import User
from haltwatch_server.errors import PasswordChangeRequiredError

PASSWORD_GATE_EXEMPT = frozenset({"/api/auth/me", "/api/auth/logout", "/api/auth/password"})


def enforce_password_gate(request: Request, user: User) -> None:
    if user.must_change_password and request.url.path not in PASSWORD_GATE_EXEMPT:
        raise PasswordChangeRequiredError()
