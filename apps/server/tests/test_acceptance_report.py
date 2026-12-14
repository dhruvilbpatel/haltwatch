"""The acceptance report's check rows never carry a secret (tests/acceptance/report.py)."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

MODULE = Path(__file__).resolve().parents[3] / "tests" / "acceptance" / "report.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("acceptance_report", MODULE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["acceptance_report"] = module
    spec.loader.exec_module(module)
    return module


report = _load()

# Made-up, test-only values in the real formats (an API key, a demo password).
KEY = "hwk_abcd1234_" + "Q" * 20 + "w" * 20
SECRET_PART = KEY.rsplit("_", 1)[1]
PASSWORD = "pV3r-not-a-real-password-x9"
Rows = list[tuple[str, str, str, str]]


def recorder() -> tuple[Rows, object]:
    rows: Rows = []

    def record(criterion: str, how: str, result: str, evidence: str) -> None:
        rows.append((criterion, how, result, evidence))

    return rows, record


def test_a_failing_assert_that_quotes_a_key_records_no_key_text() -> None:
    rows, record = recorder()
    table = f'{{"id": 1, "key_hash": "\\\\x00", "note": "{KEY}"}}'
    with (
        pytest.raises(AssertionError),
        report.CheckContext(record, "F1", "no plaintext", report.Secrets([KEY, PASSWORD])),
    ):
        # pytest rewrites this assert, so its message quotes `KEY` and the whole `table`
        assert KEY not in table and SECRET_PART not in table, "a plaintext key is stored"
    [(criterion, _, result, evidence)] = rows
    assert (criterion, result) == ("F1", "fail")
    assert "a plaintext key is stored" in evidence
    assert KEY not in evidence and SECRET_PART not in evidence
    assert "[redacted]" in evidence


def test_the_demo_password_and_unknown_key_shaped_text_are_scrubbed() -> None:
    rows, record = recorder()
    other_key = "hwk_zzzz9999_" + "a" * 40  # not registered: scrubbed by its shape
    with (
        pytest.raises(RuntimeError),
        report.CheckContext(record, "F2", "sign in", report.Secrets([PASSWORD])),
    ):
        raise RuntimeError(f"login {PASSWORD} with {other_key} failed")
    evidence = rows[0][3]
    assert PASSWORD not in evidence and other_key not in evidence and "a" * 40 not in evidence
    assert evidence == "RuntimeError: login [redacted] with [redacted] failed"


def test_a_passing_check_records_its_evidence_scrubbed() -> None:
    rows, record = recorder()
    with report.CheckContext(record, "F1", "how", report.Secrets([KEY])) as check:
        check.evidence = f"key {KEY[:13]}… and secret {SECRET_PART}"
    assert rows == [("F1", "how", "pass", "key hwk_abcd1234_… and secret [redacted]")]


def test_short_values_are_not_treated_as_secrets() -> None:
    assert report.Secrets(["", "  ", "abc"]).scrub("abc pass") == "abc pass"
