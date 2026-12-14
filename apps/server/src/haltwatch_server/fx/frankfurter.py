"""Parse Frankfurter's `latest?base=USD` response (ECB reference rates)."""

import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

CURRENCY = re.compile(r"^[A-Z]{3}$")


class FxFormatError(ValueError):
    pass


@dataclass(frozen=True)
class FxQuote:
    date: str
    rates: dict[str, Decimal]  # units per 1 USD


def parse_frankfurter(data: bytes) -> FxQuote:
    try:
        body = json.loads(data)
    except ValueError as exc:
        raise FxFormatError("not JSON") from exc
    if not isinstance(body, dict) or body.get("base") != "USD":
        raise FxFormatError("expected base USD")
    raw = body.get("rates")
    if not isinstance(raw, dict):
        raise FxFormatError("rates must be an object")
    rates: dict[str, Decimal] = {}
    for currency, value in raw.items():
        if not isinstance(currency, str) or not CURRENCY.match(currency):
            raise FxFormatError(f"bad currency code {currency!r}")
        if isinstance(value, bool) or not isinstance(value, int | float | str):
            raise FxFormatError(f"bad rate for {currency}")
        try:
            rate = Decimal(str(value))
        except InvalidOperation as exc:
            raise FxFormatError(f"bad rate for {currency}") from exc
        if not rate.is_finite() or rate <= 0:
            raise FxFormatError(f"bad rate for {currency}")
        rates[currency] = rate.quantize(Decimal("0.00000001"))
    return FxQuote(date=str(body.get("date", "")), rates=rates)
