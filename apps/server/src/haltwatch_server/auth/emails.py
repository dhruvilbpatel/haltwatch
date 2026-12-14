"""Email validation. Emails are stored lowercased so lookups ignore case."""

from email_validator import EmailNotValidError, validate_email


def normalize_email(raw: str) -> str:
    """Return the email lowercased, or raise ValueError if it isn't a valid address."""
    try:
        result = validate_email(raw.strip(), check_deliverability=False)
    except EmailNotValidError as exc:
        raise ValueError(str(exc)) from exc
    return result.normalized.lower()
