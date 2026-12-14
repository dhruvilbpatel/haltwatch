"""A fake Telegram Bot API for tests and Playwright. Haltwatch itself never starts it.

It implements the methods Haltwatch calls, keeps every message so tests can see edits, lets
tests inject updates (texts and button taps) and failures, and exposes the same through
/_fake/* routes for Playwright."""

import asyncio
import contextlib
import itertools
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

FAKE_TOKEN = "123456:TEST-token-for-fake-bot-api-000000"
_ALLOWED_TAG = re.compile(r"</?(?:b|i|u|s|code|pre)>|<a href=\"[^\"<>]*\">|</a>")
_BARE_AMP = re.compile(r"&(?!(?:amp|lt|gt|quot|#\d+|#x[0-9a-fA-F]+);)")


@dataclass
class FakeCall:
    method: str
    params: dict[str, Any]


@dataclass
class _Failure:
    status: int
    description: str
    retry_after: int | None
    times: int


@dataclass
class FakeTelegram:
    username: str = "haltwatch_test_bot"
    calls: list[FakeCall] = field(default_factory=list)
    messages: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    answers: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._updates: list[dict[str, Any]] = []
        self._update_ids = itertools.count(1)
        self._message_ids = itertools.count(100)
        self._callback_ids = itertools.count(1)
        self._failures: dict[str, list[_Failure]] = {}
        self._arrived = asyncio.Event()
        self.app = Starlette(
            routes=[
                Route("/bot{token}/{method}", self._bot_api, methods=["GET", "POST"]),
                Route("/_fake/text", self._control_text, methods=["POST"]),
                Route("/_fake/callback", self._control_callback, methods=["POST"]),
                Route("/_fake/messages", self._control_messages, methods=["GET"]),
                Route("/_fake/reset", self._control_reset, methods=["POST"]),
            ]
        )

    # --- test controls ------------------------------------------------------------

    def fail(
        self,
        method: str,
        *,
        status: int,
        description: str,
        retry_after: int | None = None,
        times: int = 1,
    ) -> None:
        self._failures.setdefault(method, []).append(
            _Failure(status, description, retry_after, times)
        )

    def push_text(
        self,
        chat_id: int,
        user_id: int,
        text: str,
        *,
        chat_type: str = "private",
        username: str | None = "tester",
    ) -> int:
        update_id = next(self._update_ids)
        sender: dict[str, Any] = {"id": user_id, "is_bot": False, "first_name": "Test"}
        if username:
            sender["username"] = username
        self._updates.append(
            {
                "update_id": update_id,
                "message": {
                    "message_id": next(self._message_ids),
                    "date": int(time.time()),
                    "chat": {"id": chat_id, "type": chat_type},
                    "from": sender,
                    "text": text,
                },
            }
        )
        self._arrived.set()
        return update_id

    def push_callback(self, chat_id: int, user_id: int, data: str, *, message_id: int) -> int:
        update_id = next(self._update_ids)
        self._updates.append(
            {
                "update_id": update_id,
                "callback_query": {
                    "id": str(next(self._callback_ids)),
                    "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
                    "chat_instance": "1",
                    "data": data,
                    "message": {
                        "message_id": message_id,
                        "date": int(time.time()),
                        "chat": {"id": chat_id, "type": "private"},
                        "text": "",
                    },
                },
            }
        )
        self._arrived.set()
        return update_id

    def sent(self, method: str) -> list[dict[str, Any]]:
        return [call.params for call in self.calls if call.method == method]

    def reset(self) -> None:
        self.calls.clear()
        self.messages.clear()
        self.answers.clear()
        self._updates.clear()
        self._failures.clear()

    # --- the Bot API --------------------------------------------------------------

    async def _params(self, request: Request) -> dict[str, Any]:
        if request.method == "GET":
            raw: dict[str, Any] = dict(request.query_params)
        elif request.headers.get("content-type", "").startswith("application/json"):
            raw = await request.json()
        else:
            # Form-encoded by hand: Starlette's request.form() needs python-multipart.
            raw = dict(parse_qsl((await request.body()).decode(), keep_blank_values=True))
        params: dict[str, Any] = {}
        for key, value in raw.items():
            if isinstance(value, str):
                try:
                    params[key] = json.loads(value)
                except ValueError:
                    params[key] = value
            else:
                params[key] = value
        return params

    def _failure(self, method: str) -> JSONResponse | None:
        queue = self._failures.get(method)
        if not queue:
            return None
        failure = queue[0]
        failure.times -= 1
        if failure.times <= 0:
            queue.pop(0)
        body: dict[str, Any] = {
            "ok": False,
            "error_code": failure.status,
            "description": failure.description,
        }
        if failure.retry_after is not None:
            body["parameters"] = {"retry_after": failure.retry_after}
        return JSONResponse(body, status_code=failure.status)

    async def _bot_api(self, request: Request) -> JSONResponse:
        method = request.path_params["method"]
        params = await self._params(request)
        self.calls.append(FakeCall(method, params))
        if (failed := self._failure(method)) is not None:
            return failed
        if self._bad_html(params):
            return JSONResponse(
                {
                    "ok": False,
                    "error_code": 400,
                    "description": "Bad Request: can't parse entities: unsupported start tag",
                },
                status_code=400,
            )
        handler = getattr(self, f"_m_{method}", None)
        if handler is None:
            return JSONResponse(
                {"ok": False, "error_code": 404, "description": "Not Found"}, status_code=404
            )
        result = await handler(params)
        return JSONResponse({"ok": True, "result": result})

    async def _m_getMe(self, _: dict[str, Any]) -> dict[str, Any]:  # noqa: N802
        return {"id": 1, "is_bot": True, "first_name": "Haltwatch", "username": self.username}

    async def _m_deleteWebhook(self, _: dict[str, Any]) -> bool:  # noqa: N802
        return True

    async def _m_getUpdates(self, params: dict[str, Any]) -> list[dict[str, Any]]:  # noqa: N802
        offset = int(params.get("offset") or 0)
        self._updates = [u for u in self._updates if u["update_id"] >= offset]
        if not self._updates:
            self._arrived.clear()
            timeout = float(params.get("timeout") or 0)
            if timeout > 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._arrived.wait(), min(timeout, 5.0))
        return [u for u in self._updates if u["update_id"] >= offset]

    def _message(
        self, chat_id: str, text: str, params: dict[str, Any], *, message_id: int | None = None
    ) -> dict[str, Any]:
        mid = message_id if message_id is not None else next(self._message_ids)
        reply = params.get("reply_parameters")
        self.messages[(chat_id, mid)] = {
            "text": text,
            "reply_markup": params.get("reply_markup"),
            "disable_notification": bool(params.get("disable_notification", False)),
            "reply_to": reply.get("message_id") if isinstance(reply, dict) else None,
        }
        return {
            "message_id": mid,
            "date": int(time.time()),
            "chat": {"id": int(chat_id), "type": "private"},
            "text": text,
        }

    @staticmethod
    def _bad_html(params: dict[str, Any]) -> bool:
        """Telegram answers 400 "can't parse entities" for HTML it can't read; so does the fake."""
        if params.get("parse_mode") != "HTML":
            return False
        text = str(params.get("text", ""))
        stripped = _ALLOWED_TAG.sub("", text)
        return "<" in stripped or ">" in stripped or bool(_BARE_AMP.search(stripped))

    async def _m_sendMessage(self, params: dict[str, Any]) -> dict[str, Any]:  # noqa: N802
        return self._message(str(params["chat_id"]), str(params["text"]), params)

    async def _m_editMessageText(self, params: dict[str, Any]) -> dict[str, Any]:  # noqa: N802
        chat_id, message_id = str(params["chat_id"]), int(params["message_id"])
        previous = self.messages.get((chat_id, message_id), {})
        message = self._message(chat_id, str(params["text"]), params, message_id=message_id)
        self.messages[(chat_id, message_id)]["reply_to"] = previous.get("reply_to")
        return message

    async def _m_answerCallbackQuery(self, params: dict[str, Any]) -> bool:  # noqa: N802
        self.answers.append({"id": params.get("callback_query_id"), "text": params.get("text")})
        return True

    # --- Playwright controls ------------------------------------------------------

    async def _control_text(self, request: Request) -> JSONResponse:
        body = await request.json()
        update_id = self.push_text(int(body["chat_id"]), int(body["user_id"]), str(body["text"]))
        return JSONResponse({"update_id": update_id})

    async def _control_callback(self, request: Request) -> JSONResponse:
        body = await request.json()
        update_id = self.push_callback(
            int(body["chat_id"]),
            int(body["user_id"]),
            str(body["data"]),
            message_id=int(body["message_id"]),
        )
        return JSONResponse({"update_id": update_id})

    async def _control_messages(self, _: Request) -> JSONResponse:
        return JSONResponse(
            [
                {"chat_id": chat, "message_id": mid, **message}
                for (chat, mid), message in sorted(self.messages.items(), key=lambda i: i[0][1])
            ]
        )

    async def _control_reset(self, _: Request) -> JSONResponse:
        self.reset()
        return JSONResponse({"ok": True})


def main() -> None:
    import uvicorn

    port = int(os.environ.get("FAKE_TELEGRAM_PORT", "8091"))
    host = os.environ.get("FAKE_TELEGRAM_HOST", "127.0.0.1")
    uvicorn.run(FakeTelegram().app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
