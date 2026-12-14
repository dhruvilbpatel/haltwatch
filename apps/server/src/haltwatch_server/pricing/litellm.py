"""Parsing LiteLLM's model price list (prices per token) into prices per million tokens."""

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from haltwatch_server.pricing.lookup import normalize_model

PRICED_MODES = frozenset({"chat", "completion", "responses", "embedding"})
PER_MTOK_QUANTUM = Decimal("0.00000001")
# The price columns are Numeric(18, 8): at most 10 integer digits.
MAX_PER_MTOK = Decimal(10) ** 10


class LiteLLMFormatError(Exception):
    """The data is not a LiteLLM price list."""


@dataclass(frozen=True)
class ParsedPrice:
    provider: str
    model: str
    input_per_mtok: Decimal
    output_per_mtok: Decimal
    cached_input_per_mtok: Decimal | None
    cache_write_input_per_mtok: Decimal | None = None


def _per_mtok(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        per_token = Decimal(str(value))
        if not per_token.is_finite() or per_token < 0:
            return None
        per_mtok = (per_token * 1_000_000).quantize(PER_MTOK_QUANTUM)
    except ArithmeticError:  # InvalidOperation (bad text, too many digits) or Overflow
        return None
    return per_mtok if per_mtok < MAX_PER_MTOK else None


def parse_litellm(data: bytes) -> list[ParsedPrice]:
    try:
        raw = json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise LiteLLMFormatError("Price list is not valid JSON") from exc
    if not isinstance(raw, dict):
        raise LiteLLMFormatError("Price list must be a JSON object")
    prices: dict[tuple[str, str], ParsedPrice] = {}
    for key, entry in raw.items():
        if key == "sample_spec" or not isinstance(entry, dict):
            continue
        mode = entry.get("mode")
        if not isinstance(mode, str) or mode not in PRICED_MODES:
            continue
        provider = entry.get("litellm_provider") or "unknown"
        if not isinstance(provider, str):
            continue
        provider = provider.strip().lower()
        input_price = _per_mtok(entry.get("input_cost_per_token"))
        output_price = _per_mtok(entry.get("output_cost_per_token", 0))
        if input_price is None or output_price is None:
            continue
        model = normalize_model(key)
        if (provider, model) in prices:
            continue
        prices[(provider, model)] = ParsedPrice(
            provider=provider,
            model=model,
            input_per_mtok=input_price,
            output_per_mtok=output_price,
            cached_input_per_mtok=_per_mtok(entry.get("cache_read_input_token_cost")),
            cache_write_input_per_mtok=_per_mtok(entry.get("cache_creation_input_token_cost")),
        )
    return list(prices.values())
