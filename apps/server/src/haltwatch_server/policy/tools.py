"""Tool-name patterns. Pure functions; the SDK has an identical copy.

A pattern is a tool name or a glob where `*` matches any run of characters. The most
specific match wins: an exact name, then the glob with the most literal characters, then
the rule created first."""

import re
from collections.abc import Sequence
from functools import lru_cache

PATTERN_RE = re.compile(r"^[A-Za-z0-9_.:/*-]{1,100}$")
RULE_ACTIONS = ("allow", "deny", "approve")


def valid_pattern(pattern: str) -> bool:
    return PATTERN_RE.fullmatch(pattern) is not None


@lru_cache(maxsize=1024)
def _compiled(pattern: str) -> re.Pattern[str]:
    return re.compile(".*".join(re.escape(part) for part in pattern.split("*")))


def pattern_matches(pattern: str, tool_name: str) -> bool:
    if "*" not in pattern:
        return pattern == tool_name
    return _compiled(pattern).fullmatch(tool_name) is not None


def match_rule(tool_name: str, patterns: Sequence[str]) -> int | None:
    """The index of the pattern that applies to `tool_name`, or None. `patterns` are in
    creation order, which breaks ties."""
    best: int | None = None
    best_rank = (-1, -1)
    for index, pattern in enumerate(patterns):
        if not pattern_matches(pattern, tool_name):
            continue
        rank = (1 if "*" not in pattern else 0, len(pattern.replace("*", "")))
        if rank > best_rank:  # strictly greater: an equal rank keeps the earlier rule
            best, best_rank = index, rank
    return best
