"""Tool-input fingerprints, used to spot loops. The input itself is never sent."""

import hashlib
import json
from typing import Any


def fingerprint(value: Any) -> str:
    """SHA-256 of the input's canonical JSON, first 16 hex characters. Never raises for
    inputs that aren't JSON: they are hashed through repr(). Raises only if that repr() does."""
    try:
        canonical = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=repr
        )
    except Exception:  # mixed key types, circular structures, a raising __repr__, deep nesting
        canonical = repr(value)  # may raise too: the caller then has no fingerprint
    return hashlib.sha256(canonical.encode("utf-8", errors="replace")).hexdigest()[:16]
