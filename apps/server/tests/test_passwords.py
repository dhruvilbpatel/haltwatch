import io

import pytest

from haltwatch_server import cli
from haltwatch_server.auth.passwords import hash_password, verify_password

DUMMY_PASSWORD = "haltwatch-dummy-password"


def test_correct_password_verifies() -> None:
    assert verify_password(hash_password("correct horse battery"), "correct horse battery")


def test_wrong_password_rejected() -> None:
    assert not verify_password(hash_password("correct horse battery"), "wrong password!!")


@pytest.mark.parametrize("password", ["", "anything", DUMMY_PASSWORD])
def test_none_hash_rejected(password: str) -> None:
    assert not verify_password(None, password)


def test_empty_hash_rejected_even_for_dummy_password() -> None:
    assert not verify_password("", DUMMY_PASSWORD)


def test_garbage_hash_rejected() -> None:
    assert not verify_password("not-a-real-hash", "whatever")


def test_password_stdin_strips_crlf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("s3cret-passphrase\r\n"))
    assert cli.read_password_stdin() == "s3cret-passphrase"
