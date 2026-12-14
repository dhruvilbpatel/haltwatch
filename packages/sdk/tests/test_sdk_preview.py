import dataclasses
import datetime
import decimal
import enum
import json
import logging
from typing import Any, NamedTuple

import pytest

from haltwatch.preview import MASK, MAX_PREVIEW_BYTES, build_preview, summary_preview


def size(preview: dict[str, object]) -> int:
    return len(json.dumps(preview, ensure_ascii=False).encode())


def test_plain_values_pass_through() -> None:
    assert build_preview({"to": "a@b.c", "n": 3, "ok": True, "none": None}) == {
        "to": "a@b.c",
        "n": 3,
        "ok": True,
        "none": None,
    }


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "PASSWD",
        "api_key",
        "apiKey",
        "x-api-key",
        "token",
        "access_token",
        "Authorization",
        "secret",
        "client_secret",
        "cookie",
        "session_id",
        "private_key",
        "credentials",
        "auth",
    ],
)
def test_secret_keys_are_masked_at_any_depth(key: str) -> None:
    assert build_preview({key: "sk-123"}) == {key: MASK}
    assert build_preview({"outer": {"inner": [{key: "sk-123"}]}}) == {
        "outer": {"inner": [{key: MASK}]}
    }


def test_caps() -> None:
    long = build_preview({"body": "x" * 5_000_000})
    assert len(long["body"]) == 200 and long["body"].endswith("…")
    assert build_preview({"blob": b"\x00" * 42}) == {"blob": "<42 bytes>"}
    deep = build_preview({"a": {"b": {"c": {"d": {"e": 1}}}}})
    assert deep == {"a": {"b": {"c": "…"}}}
    items = build_preview({"xs": list(range(30))})
    assert items["xs"][:20] == list(range(20)) and items["xs"][20] == "… 10 more"
    wide = build_preview({f"k{n}": "v" * 150 for n in range(40)})
    assert size(wide) <= MAX_PREVIEW_BYTES


def test_keys_alone_too_large() -> None:
    huge = build_preview({("k" * 90) + str(n): 1 for n in range(40)})
    assert huge == {"…": "arguments too large to preview"}


def test_odd_objects() -> None:
    class Loud:
        def __repr__(self) -> str:
            raise RuntimeError("no repr")

    class Slotted:
        __slots__ = ("api_key",)

        def __init__(self) -> None:
            self.api_key = "sk-live-123"

        def __repr__(self) -> str:
            return f"Slotted(api_key={self.api_key!r})"

    preview = build_preview({"loud": Loud(), "slotted": Slotted()})
    assert preview == {"loud": {}, "slotted": "<Slotted>"}  # never the repr
    assert build_preview({1: "int key"}) == {"1": "int key"}  # type: ignore[dict-item]


def test_summary_variants(caplog: pytest.LogCaptureFixture) -> None:
    args = {"to": "a@b.c", "subject": "Hi", "api_key": "sk"}
    assert summary_preview(None, args, "send") == {"to": "a@b.c", "subject": "Hi", "api_key": MASK}
    assert summary_preview(False, args, "send") == {}
    text = summary_preview(lambda to, subject, **_: f"Email to {to}: {subject}", args, "send")
    assert text == {"summary": "Email to a@b.c: Hi"}
    capped = summary_preview(lambda **_: "y" * 2000, args, "send")
    assert capped["summary"] == "y" * 982 + "…"  # 985 bytes of text + the 15-byte wrapper = 1000
    assert size(capped) == MAX_PREVIEW_BYTES

    def broken(**_: object) -> str:
        raise ValueError("boom")

    with caplog.at_level(logging.WARNING, logger="haltwatch"):
        fallback = summary_preview(broken, args, "send_once")
        summary_preview(broken, args, "send_once")
    assert fallback["api_key"] == MASK
    assert sum("send_once" in r.getMessage() for r in caplog.records) == 1
    assert summary_preview(lambda **_: 42, args, "num")["to"] == "a@b.c"  # not a string


def test_preview_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    import haltwatch.preview as module

    def explode(*_: object, **__: object) -> object:
        raise RuntimeError("bug")

    monkeypatch.setattr(module, "_value", explode)
    assert build_preview({"a": 1}) == {"…": "preview unavailable"}


def test_tool_accepts_summary() -> None:
    import haltwatch

    @haltwatch.tool(summary=lambda to, **_: f"to {to}")
    def send(to: str, body: str) -> str:
        return to

    @haltwatch.tool(summary=False)
    def rotate() -> None:
        return None

    assert send("a@b.c", "hi") == "a@b.c"
    assert rotate() is None


def test_huge_dicts_are_fast_and_still_masked() -> None:
    import time

    for count in (20_000, 1_000_000):
        huge = {f"k{n}": "v" * 50 for n in range(count)}  # built outside the timed part
        started = time.monotonic()
        preview = build_preview(huge)
        assert time.monotonic() - started < 1
        assert size(preview) <= MAX_PREVIEW_BYTES
    # Within the key cap but still too big: shrinks quickly and keeps the mask.
    wide = {f"k{n}": "v" * 50 for n in range(150)}
    wide["password"] = "hunter2"
    started = time.monotonic()
    preview = build_preview(wide)
    assert time.monotonic() - started < 1
    assert size(preview) <= MAX_PREVIEW_BYTES
    assert preview.get("password", MASK) == MASK
    nested = build_preview({"d": {f"k{n}": n for n in range(1_000_000)}})
    assert nested["d"]["…"] == "999980 more"


@pytest.mark.parametrize("text", ["漢" * 1000, "😀" * 1000, '"\n' * 800, "ab" + "漢" * 400])
def test_summary_is_capped_by_bytes(text: str) -> None:
    preview = summary_preview(lambda **_: text, {}, "t")
    assert size(preview) <= MAX_PREVIEW_BYTES
    assert preview["summary"].endswith("…") or preview["summary"] == text
    assert text.startswith(preview["summary"].rstrip("…"))


def test_lone_surrogates_never_raise() -> None:
    preview = summary_preview(lambda **_: "a\ud800b", {}, "t")
    assert preview == {"summary": "a\ufffdb"}
    assert size(preview) <= MAX_PREVIEW_BYTES
    assert summary_preview(lambda **_: "\ud800" * 3000, {}, "t")["summary"].endswith("…")
    assert build_preview({"k\ud800": "v\udfff"}) == {"k\ufffd": "v\ufffd"}


def test_huge_keys_are_bounded() -> None:
    import time

    started = time.monotonic()
    preview = build_preview({("k" * 1_000_000) + str(n): 1 for n in range(200)})
    assert time.monotonic() - started < 1
    assert size(preview) <= MAX_PREVIEW_BYTES
    secret = build_preview({("x" * 500_000) + "password": "p", "password" + "x" * 500_000: "p"})
    assert set(secret.values()) == {MASK}


def test_objects_are_walked_like_dicts_and_masked() -> None:
    @dataclasses.dataclass
    class Cfg:
        host: str
        api_key: str

    class Model:  # pydantic-like
        def model_dump(self) -> dict[str, object]:
            return {"host": "smtp", "token": "sk-live-123", "inner": Cfg("smtp", "sk-live-456")}

    class Plain:
        def __init__(self) -> None:
            self.host = "smtp"
            self.api_key = "sk-live-789"
            self._client = Cfg("smtp", "sk-live-000")

    preview = build_preview({"cfg": Cfg("smtp", "sk-live-123"), "model": Model(), "obj": Plain()})
    assert preview == {
        "cfg": {"host": "smtp", "api_key": MASK},
        "model": {"host": "smtp", "token": MASK, "inner": {"host": "smtp", "api_key": MASK}},
        "obj": {"host": "smtp", "api_key": MASK, "_client": {"host": "smtp", "api_key": MASK}},
    }
    assert "sk-live" not in json.dumps(preview)


def test_objects_keep_the_depth_cap_and_never_raise() -> None:
    class Node:
        def __init__(self, child: object) -> None:
            self.child = child

    deep: object = "leaf"
    for _ in range(10):
        deep = Node(deep)
    assert build_preview({"n": deep}) == {"n": {"child": {"child": "…"}}}

    class BadDump:
        def model_dump(self) -> dict[str, object]:
            raise RuntimeError("boom")

    class NotADict:
        def model_dump(self) -> str:
            return "api_key=sk-live-123"

    assert build_preview({"a": BadDump(), "b": NotADict()}) == {"a": "<BadDump>", "b": "<NotADict>"}


def test_known_value_types_show_their_text() -> None:
    when = datetime.datetime(2026, 10, 11, 14, 2, tzinfo=datetime.UTC)
    preview = build_preview(
        {"when": when, "amount": decimal.Decimal("9.50"), "color": Color.RED, "fn": len}
    )
    assert preview == {
        "when": "2026-10-11 14:02:00+00:00",
        "amount": "9.50",
        "color": "Color.RED",
        "fn": "<builtin_function_or_method>",
    }


class URL(NamedTuple):  # like SQLAlchemy's engine.URL
    user: str
    password: str


def test_named_tuples_are_walked_like_dicts_and_masked() -> None:
    preview = build_preview({"url": URL("u", "sk-live-8"), "urls": [URL("v", "sk-live-9")]})
    assert preview == {
        "url": {"user": "u", "password": MASK},
        "urls": [{"user": "v", "password": MASK}],
    }
    assert "sk-live" not in json.dumps(preview)
    assert build_preview({"pair": (1, 2)}) == {"pair": [1, 2]}  # a plain tuple stays a list


def test_named_tuples_that_misbehave_never_raise() -> None:
    class Broken(tuple[str]):  # a named-tuple look-alike
        _fields = ("password",)

        def _asdict(self) -> dict[str, Any]:
            raise RuntimeError("boom")

    class NotADict(Broken):
        def _asdict(self) -> Any:
            return ["sk-live-2"]

    preview = build_preview({"b": Broken(("sk-live-1",)), "n": NotADict(("sk-live-2",))})
    assert preview == {"b": "<Broken>", "n": "<NotADict>"}


def test_objects_past_the_depth_cap_are_not_dumped() -> None:
    dumped = []

    class Model:
        def model_dump(self) -> dict[str, object]:
            dumped.append(1)
            return {"x": 1}

    assert build_preview({"a": {"b": {"c": Model()}}}) == {"a": {"b": {"c": "…"}}}
    assert dumped == []


class Color(enum.Enum):
    RED = "red"


def test_secret_types_show_as_the_mask() -> None:
    from pydantic import BaseModel, SecretBytes, SecretStr

    class M(BaseModel):
        note: SecretStr
        blob: SecretBytes
        host: str

    preview = build_preview(
        {"m": M(note="sk-live-1", blob=b"sk-live-2", host="h"), "s": SecretStr("sk-live-3")}
    )
    assert preview == {"m": {"note": MASK, "blob": MASK, "host": "h"}, "s": MASK}
