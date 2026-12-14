"""Tool rules as the SDK caches them, and the matcher. The matching algorithm is identical
to the server's (haltwatch_server/policy/tools.py); a shared case table tests both."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

ACTIONS = frozenset({"allow", "deny", "approve"})


@dataclass(frozen=True)
class Rule:
    pattern: str
    action: str
    timeout_s: int


@dataclass(frozen=True)
class Rules:
    version: int
    items: tuple[Rule, ...]

    def match(self, tool_name: str) -> Rule | None:
        index = match_rule(tool_name, [rule.pattern for rule in self.items])
        return self.items[index] if index is not None else None


@lru_cache(maxsize=1024)
def _compiled(pattern: str) -> re.Pattern[str]:
    return re.compile(".*".join(re.escape(part) for part in pattern.split("*")))


def pattern_matches(pattern: str, tool_name: str) -> bool:
    if "*" not in pattern:
        return pattern == tool_name
    return _compiled(pattern).fullmatch(tool_name) is not None


def match_rule(tool_name: str, patterns: Sequence[str]) -> int | None:
    best: int | None = None
    best_rank = (-1, -1)
    for index, pattern in enumerate(patterns):
        if not pattern_matches(pattern, tool_name):
            continue
        rank = (1 if "*" not in pattern else 0, len(pattern.replace("*", "")))
        if rank > best_rank:
            best, best_rank = index, rank
    return best


def parse_rules(data: Any) -> Rules | None:
    if not isinstance(data, dict):
        return None
    version, items = data.get("version"), data.get("rules")
    if not isinstance(version, int) or isinstance(version, bool) or not isinstance(items, list):
        return None
    rules: list[Rule] = []
    for item in items:
        if not isinstance(item, dict):
            return None
        pattern, action, timeout = item.get("pattern"), item.get("action"), item.get("timeout_s")
        if not isinstance(pattern, str) or action not in ACTIONS:
            return None
        if not isinstance(timeout, int) or isinstance(timeout, bool):
            return None
        rules.append(Rule(pattern, str(action), timeout))
    return Rules(version, tuple(rules))
