"""Mapping parsed spans to the internal span shape, which follows OTel GenAI names.

Pure functions, no database. Content attributes are dropped here, and size caps and
Postgres-safe values are applied here, so the writer can store whatever comes out.
"""

import contextlib
import hashlib
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from haltwatch_server.ingest.otlp import STATUS_ERROR, STATUS_OK, RawSpan

MAX_VALUE_BYTES = 1024
MAX_ATTRIBUTES_BYTES = 16 * 1024
MAX_NAME_LENGTH = 200
MAX_STATUS_MESSAGE_LENGTH = 500
MAX_INT32 = 2**31 - 1
MAX_DEPTH = 16
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

MODEL_OPERATIONS = frozenset({"chat", "text_completion", "generate_content", "embeddings"})
AGENT_OPERATIONS = frozenset({"invoke_agent", "create_agent"})
OPENINFERENCE_KINDS = {
    "LLM": "model",
    "EMBEDDING": "model",
    "TOOL": "tool",
    "AGENT": "agent",
    "CHAIN": "agent",
}

PROVIDER_KEYS = ("gen_ai.provider.name", "gen_ai.system", "llm.provider", "llm.system")
MODEL_KEYS = ("gen_ai.response.model", "gen_ai.request.model", "llm.model_name")
INPUT_TOKEN_KEYS = (
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.prompt_tokens",
    "llm.token_count.prompt",
)
OUTPUT_TOKEN_KEYS = (
    "gen_ai.usage.output_tokens",
    "gen_ai.usage.completion_tokens",
    "llm.token_count.completion",
)
CACHED_TOKEN_KEYS = (
    "gen_ai.usage.cache_read.input_tokens",
    "gen_ai.usage.cached_input_tokens",
    "llm.token_count.prompt_details.cache_read",
)
CACHE_WRITE_TOKEN_KEYS = (
    "gen_ai.usage.cache_creation.input_tokens",
    "gen_ai.usage.cache_creation_input_tokens",
)
TOOL_NAME_KEYS = ("gen_ai.tool.name", "tool.name")
TOOL_INPUT_KEYS = ("gen_ai.tool.call.arguments", "input.value")
FINGERPRINT_KEY = "haltwatch.tool.input_fp"

CONTENT_KEYS = frozenset(
    {
        "gen_ai.input.messages",
        "gen_ai.output.messages",
        "gen_ai.system_instructions",
        "gen_ai.tool.call.arguments",
        "gen_ai.tool.call.result",
        "input.value",
        "output.value",
    }
)
# A denylist of known content keys, written lower case: keys match ignoring case and
# surrounding whitespace. Every entry matches as a prefix, so indexed
# families such as "llm.prompts.0.prompt.text" are covered. Extend it when an instrumentation
# library puts prompts, outputs, documents or tool payloads under a new name.
CONTENT_PREFIXES = (
    "gen_ai.prompt",
    "gen_ai.completion",
    "llm.input_messages",
    "llm.output_messages",
    # OpenInference
    "llm.prompts",
    "llm.prompt_template",
    "llm.function_call",
    "retrieval.documents",
    "embedding.text",
    "embedding.embeddings",
    "reranker.input_documents",
    "reranker.output_documents",
    "tool.parameters",
    # Pydantic AI
    "pydantic_ai.all_messages",
    "tool_arguments",
    "tool_response",
    "final_result",
    # Traceloop
    "traceloop.entity.input",
    "traceloop.entity.output",
    # Vercel AI SDK
    "ai.prompt",
    "ai.response.text",
    "ai.response.object",
    "ai.response.toolcalls",
    "ai.toolcall.args",
    "ai.toolcall.result",
    # Langfuse
    "langfuse.observation.input",
    "langfuse.observation.output",
    # MLflow
    "mlflow.spaninputs",
    "mlflow.spanoutputs",
)
HEX_DIGITS = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class MappedSpan:
    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    kind: str
    provider: str | None
    model: str | None
    tool_name: str | None
    status: str
    status_message: str
    start_time: datetime
    end_time: datetime
    duration_ms: int
    tokens_in: int | None
    tokens_out: int | None
    cached_input_tokens: int | None
    cache_write_tokens: int | None
    tool_input_fp: str | None
    attributes: dict[str, Any]
    truncated: bool
    parent_is_remote: bool = False

    @property
    def is_root(self) -> bool:
        """The run's root: no parent, or a parent in another service (W3C remote flag)."""
        return self.parent_span_id is None or self.parent_is_remote


def is_content_key(key: str) -> bool:
    folded = key.strip().lower()
    return folded in CONTENT_KEYS or folded.startswith(CONTENT_PREFIXES)


def ns_to_datetime(ns: int) -> datetime:
    """Raises ValueError for negative timestamps and ones datetime can't hold."""
    if ns < 0:
        raise ValueError(f"Timestamp before 1970: {ns}")
    try:
        return EPOCH + timedelta(microseconds=ns // 1000)
    except OverflowError as exc:
        raise ValueError(f"Timestamp out of range: {ns}") from exc


def classify(attributes: dict[str, Any]) -> str:
    operation = attributes.get("gen_ai.operation.name")
    if isinstance(operation, str):
        if operation in MODEL_OPERATIONS:
            return "model"
        if operation == "execute_tool":
            return "tool"
        if operation in AGENT_OPERATIONS:
            return "agent"
    oi_kind = attributes.get("openinference.span.kind")
    if isinstance(oi_kind, str):
        return OPENINFERENCE_KINDS.get(oi_kind.upper(), "other")
    return "other"


def fingerprint_value(value: Any) -> str | None:
    """SHA-256 of a tool input's canonical JSON, first 16 hex characters.

    None when the input can't be serialized: a shared placeholder would make unrelated calls
    look like repeats.
    """
    if isinstance(value, str):
        with contextlib.suppress(ValueError, RecursionError):
            value = json.loads(value)
    try:
        canonical = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
        )
    except (ValueError, TypeError, RecursionError):
        # Digit-limit overflow, nesting too deep, or mixed-type keys.
        return None
    return hashlib.sha256(canonical.encode("utf-8", errors="replace")).hexdigest()[:16]


def _tool_fingerprint(attributes: dict[str, Any]) -> str | None:
    given = attributes.get(FINGERPRINT_KEY)
    if isinstance(given, str) and len(given) == 16 and set(given.lower()) <= HEX_DIGITS:
        return given.lower()
    for key in TOOL_INPUT_KEYS:
        if attributes.get(key) is not None:
            return fingerprint_value(attributes[key])
    return None


def clean_text(value: str) -> str:
    # Lone surrogates can't be encoded as UTF-8, and Postgres rejects them too.
    return value.replace("\x00", "").encode("utf-8", errors="replace").decode()


def _text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = clean_text(value).strip()[:limit]
    return cleaned or None


def _first_text(attributes: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = _text(attributes.get(key), MAX_NAME_LENGTH)
        if value is not None:
            return value
    return None


def _first_count(attributes: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = attributes.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, float) and math.isfinite(value) and value.is_integer():
            value = int(value)
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            value = int(value[:12]) if len(value) <= 12 else MAX_INT32
        if isinstance(value, int) and value >= 0:
            return min(value, MAX_INT32)
    return None


def _postgres_safe(value: Any, lossy: list[bool], depth: int = 0) -> Any:
    """jsonb rejects NaN, Infinity and \\u0000; replace them. Also bounds depth and int size."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) >= 2**63:
        if abs(value) < 10**30:
            return str(value)
        lossy.append(True)
        return "<huge int>"
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, (list, dict)) and depth >= MAX_DEPTH:
        lossy.append(True)
        return "<too deeply nested>"
    if isinstance(value, list):
        return [_postgres_safe(item, lossy, depth + 1) for item in value]
    if isinstance(value, dict):
        return {clean_text(str(k)): _postgres_safe(v, lossy, depth + 1) for k, v in value.items()}
    return value


def _cut_utf8(text: str, limit: int) -> tuple[str, bool]:
    data = text.encode()
    if len(data) <= limit:
        return text, False
    return data[:limit].decode("utf-8", errors="ignore"), True


def _cap_value(value: Any) -> tuple[Any, bool]:
    lossy: list[bool] = []
    safe = _postgres_safe(value, lossy)
    replaced = bool(lossy)
    if isinstance(safe, str):
        cut_text, cut = _cut_utf8(safe, MAX_VALUE_BYTES)
        return cut_text, cut or replaced
    if isinstance(safe, (list, dict)):
        encoded = json.dumps(safe, ensure_ascii=False)
        if len(encoded.encode()) > MAX_VALUE_BYTES:
            return _cut_utf8(encoded, MAX_VALUE_BYTES)[0], True
    return safe, replaced


def cap_attributes(attributes: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Strip content keys, then cap each value at 1 KB and the set at 16 KB (largest dropped first).

    Keys are cleaned before the content check, so a NUL inside a key can't dodge the denylist.
    """
    truncated = False
    capped: dict[str, Any] = {}
    sizes: dict[str, int] = {}
    for key, value in attributes.items():
        clean_key = clean_text(key)
        if is_content_key(clean_key):
            continue
        clean_key = clean_key[:MAX_NAME_LENGTH]
        safe, cut = _cap_value(value)
        truncated = truncated or cut
        capped[clean_key] = safe
        sizes[clean_key] = len(json.dumps({clean_key: safe}, ensure_ascii=False).encode())
    total = sum(sizes.values())
    if total > MAX_ATTRIBUTES_BYTES:
        truncated = True
        for key in sorted(sizes, key=sizes.__getitem__, reverse=True):
            if total <= MAX_ATTRIBUTES_BYTES:
                break
            total -= sizes[key]
            del capped[key]
    return capped, truncated


def map_span(raw: RawSpan) -> MappedSpan:
    """Map one parsed span. Raises ValueError if its timestamps can't be represented."""
    attributes = raw.attributes
    kind = classify(attributes)
    start_time = ns_to_datetime(raw.start_ns)
    end_time = ns_to_datetime(raw.end_ns)
    capped, truncated = cap_attributes(attributes)
    name = _text(raw.name, MAX_NAME_LENGTH) or "unnamed"
    return MappedSpan(
        trace_id=raw.trace_id,
        span_id=raw.span_id,
        parent_span_id=raw.parent_span_id,
        name=name,
        kind=kind,
        provider=_first_text(attributes, PROVIDER_KEYS),
        model=_first_text(attributes, MODEL_KEYS),
        tool_name=_first_text(attributes, TOOL_NAME_KEYS),
        status={STATUS_OK: "ok", STATUS_ERROR: "error"}.get(raw.status_code, "unset"),
        status_message=_text(raw.status_message, MAX_STATUS_MESSAGE_LENGTH) or "",
        start_time=start_time,
        end_time=end_time,
        duration_ms=min(max((raw.end_ns - raw.start_ns) // 1_000_000, 0), MAX_INT32),
        tokens_in=_first_count(attributes, INPUT_TOKEN_KEYS),
        tokens_out=_first_count(attributes, OUTPUT_TOKEN_KEYS),
        cached_input_tokens=_first_count(attributes, CACHED_TOKEN_KEYS),
        cache_write_tokens=_first_count(attributes, CACHE_WRITE_TOKEN_KEYS),
        tool_input_fp=_tool_fingerprint(attributes) if kind == "tool" else None,
        attributes=capped,
        truncated=truncated or len(raw.name) > MAX_NAME_LENGTH,
        parent_is_remote=raw.parent_is_remote,
    )
