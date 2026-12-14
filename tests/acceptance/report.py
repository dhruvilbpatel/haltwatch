"""The acceptance report: result rows as JSON lines, and the markdown they become.

The checks call `append_row` (through the `record` fixture); `fresh_install.py` calls
`read_rows` and `render` once they have run. Rows are grouped by criterion ID.
"""

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

Result = Literal["pass", "fail", "measured"]
RESULTS: tuple[Result, ...] = ("pass", "fail", "measured")
SECTIONS = {
    "F": "Functional criteria (doc 02)",
    "T": "Non-functional targets",
}


@dataclass(frozen=True)
class Row:
    id: str
    how: str
    result: Result
    evidence: str


REDACTED = "[redacted]"
# An agent key's 40-character secret part; scrubbed even when quoted without its prefix.
_KEY_SECRET = re.compile(r"hwk_[a-z0-9]{8}_([A-Za-z0-9]{40})")


class Secrets:
    """Values that must never reach a report row or a log: API keys and the demo password."""

    def __init__(self, values: Iterable[str] = ()) -> None:
        self._values: set[str] = set()
        for value in values:
            self.add(value)

    def add(self, value: str) -> None:
        value = value.strip()
        if len(value) < 6:  # too short to be a secret, and would scrub ordinary words
            return
        self._values.add(value)
        if match := _KEY_SECRET.fullmatch(value):
            self._values.add(match.group(1))

    def scrub(self, text: str) -> str:
        for value in sorted(self._values, key=len, reverse=True):
            text = text.replace(value, REDACTED)
        return _KEY_SECRET.sub(REDACTED, text)  # any key-shaped text, known or not


def append_row(path: Path, row: Row) -> None:
    if row.result not in RESULTS:
        raise ValueError(f"result must be one of {RESULTS}, not {row.result!r}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(asdict(row)) + "\n")


def read_rows(path: Path) -> list[Row]:
    if not path.exists():
        return []
    rows: list[Row] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            data = json.loads(line)
            rows.append(Row(data["id"], data["how"], data["result"], data["evidence"]))
    return rows


def _id_key(criterion: str) -> tuple[str, int, str]:
    match = re.fullmatch(r"([A-Za-z]+)(\d+)(.*)", criterion)
    if match is None:
        return (criterion, 0, "")
    return (match.group(1), int(match.group(2)), match.group(3))


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def render_table(rows: Iterable[Row]) -> str:
    """One table per section; within it, rows grouped by criterion ID in natural order
    (F2 before F10), each ID's rows in the order they were recorded."""
    by_id: dict[str, list[Row]] = {}
    for row in rows:
        by_id.setdefault(row.id, []).append(row)
    by_section: dict[str, list[str]] = {}
    for criterion in sorted(by_id, key=_id_key):
        prefix = _id_key(criterion)[0]
        by_section.setdefault(SECTIONS.get(prefix, "Other checks"), []).append(criterion)
    parts: list[str] = []
    for section, ids in by_section.items():
        parts += [f"## {section}", "", "| ID | How it was checked | Result | Evidence |"]
        parts.append("|---|---|---|---|")
        for criterion in ids:
            for row in by_id[criterion]:
                result = f"**{row.result}**" if row.result == "fail" else row.result
                parts.append(
                    f"| {_cell(row.id)} | {_cell(row.how)} | {result} | {_cell(row.evidence)} |"
                )
        parts.append("")
    return "\n".join(parts)


def summary(rows: Iterable[Row]) -> dict[str, list[str]]:
    """Criterion IDs by overall result: an ID fails if any of its rows failed."""
    results: dict[str, set[str]] = {}
    for row in rows:
        results.setdefault(row.id, set()).add(row.result)
    out: dict[str, list[str]] = {"pass": [], "fail": [], "measured": []}
    for criterion in sorted(results, key=_id_key):
        seen = results[criterion]
        overall = "fail" if "fail" in seen else "pass" if "pass" in seen else "measured"
        out[overall].append(criterion)
    return out


def render(rows: list[Row], header: list[tuple[str, str]], notes: list[str]) -> str:
    """The whole report: a title, a key/value header, the tables, then free-form notes."""
    lines = ["# Fresh-install acceptance run", ""]
    lines += [f"- **{key}:** {value}" for key, value in header]
    by_result = summary(rows)
    lines += [
        f"- **Passed:** {', '.join(by_result['pass']) or 'none'}",
        f"- **Failed:** {', '.join(by_result['fail']) or 'none'}",
        f"- **Measured:** {', '.join(by_result['measured']) or 'none'}",
        "",
    ]
    lines.append(render_table(rows) if rows else "No checks recorded a row.\n")
    if notes:
        lines += ["## Run notes", ""] + [f"- {note}" for note in notes] + [""]
    return "\n".join(lines)


RecordRow = Callable[[str, str, Result, str], None]


class Check:
    """The evidence for one check; `result` may be set to "measured"."""

    def __init__(self) -> None:
        self.evidence = ""
        self.result: Result = "pass"


class CheckContext:
    """`with CheckContext(record, "F1", "how", secrets) as c: ...; c.evidence = "..."` records
    one row: pass (or c.result) when the block finishes, fail with the error when it raises.
    Every recorded text goes through `secrets.scrub` first, so an assertion message that
    quotes a key or the password can't reach the report."""

    def __init__(self, record: RecordRow, criterion: str, how: str, secrets: Secrets) -> None:
        self._record, self._criterion, self._how = record, criterion, how
        self._secrets = secrets
        self._check = Check()

    def __enter__(self) -> Check:
        return self._check

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, _: object
    ) -> None:
        scrub = self._secrets.scrub
        if error is None:
            evidence = scrub(self._check.evidence)
            self._record(self._criterion, scrub(self._how), self._check.result, evidence)
            return
        detail = f"{type(error).__name__}: {error}".strip()
        if self._check.evidence:
            detail += f" (so far: {self._check.evidence})"
        self._record(self._criterion, scrub(self._how), "fail", scrub(detail)[:800])
