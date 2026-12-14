"""The acceptance run's performance verdicts can't pass on nothing (scripts/acceptance/measure.py):
a backup check that compared no tables, or fewer than the database has, fails; a log check
fails on any line that isn't JSON, in every service it looks at."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

MODULE = Path(__file__).resolve().parents[3] / "scripts" / "acceptance" / "measure.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("acceptance_measure", MODULE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["acceptance_measure"] = module
    spec.loader.exec_module(module)
    return module


measure = _load()


def backup(counts: dict[str, tuple[int, int]], expected: int) -> object:
    return measure.BackupResult(counts, 1, 0.1, 0.1, "snap", expected)


def test_a_backup_check_that_compared_no_tables_fails() -> None:
    assert backup({}, 0).problems == ["no tables were compared"]


def test_a_backup_check_must_compare_every_public_table() -> None:
    problems = backup({"agents": (3, 3), "runs": (5, 5)}, 3).problems
    assert problems == ["2 tables compared, but public has 3"]


def test_a_table_missing_or_different_after_the_restore_fails() -> None:
    problems = backup({"agents": (3, 3), "runs": (5, 4), "spans": (9, -1)}, 3).problems
    assert problems == ["counts differ (dump, restore): runs 5/4, spans 9/-1"]


def test_a_complete_equal_backup_has_no_problems() -> None:
    assert backup({"agents": (3, 3), "runs": (5, 5)}, 2).problems == []


def test_a_log_with_lines_that_are_not_json_fails() -> None:
    logs = measure.LogCheck(10, 9, 0, 0, ["plain text"])
    assert logs.problems("worker", requests=False) == ["worker: 1 of 10 lines aren't JSON"]


def test_api_logs_need_request_lines_and_each_needs_its_id() -> None:
    assert measure.LogCheck(0, 0, 0, 0, []).problems("api") == ["api: no log lines"]
    assert measure.LogCheck(5, 5, 0, 0, []).problems("api") == ["api: no request lines"]
    assert measure.LogCheck(5, 5, 4, 3, []).problems("api") == [
        "api: 1 of 4 request lines have no request_id"
    ]
    assert measure.LogCheck(5, 5, 4, 4, []).problems("api") == []
