"""A scripted stand-in for the Claude Code CLI, for the offline demo: no CLI runs and no model is
called. It speaks the control protocol of claude-agent-sdk 0.2.168, as the CLI does: it answers
`initialize`, sends hooks as `hook_callback` requests and calls the in-process MCP tools with
`mcp_message` requests. Every reply reports claude-haiku-5-5 usage, half of its input read from
the prompt cache, so Haltwatch prices it (cache reads included) and budgets bite."""

import asyncio
import itertools
import json
from collections.abc import AsyncIterator, Mapping
from typing import Any

from claude_agent_sdk import Transport

MODEL = "claude-haiku-5-5"
SESSION_ID = "demo-session"
QUOTE = "<quote the last tool result>"
_END = object()  # stdout closed: the stream ends


def script(scenario: str, *, to: str, max_calls: int) -> list[tuple[str, dict[str, str]] | str]:
    """One item per model response: (tool, arguments) asks for a tool; text ends the run."""
    if scenario == "budget":
        calls: list[tuple[str, dict[str, str]] | str] = [
            ("lookup_order", {"order_id": f"A{i}"}) for i in range(1, max_calls + 1)
        ]
        return [*calls, "Done checking orders."]
    if scenario == "approval":
        email = {"to": to, "subject": "Invoice overdue", "body": "Hello, your invoice is overdue."}
        return [("send_email", email), QUOTE]
    return [("lookup_order", {"order_id": "A1"}), "Order A1 has shipped."]


class Decision:
    """The combined answer of every hook callback of one event (the most restrictive wins)."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self.stop: str | None = None
        self.deny: str | None = None
        for response in responses:
            if response.get("continue") is False:
                self.stop = str(response.get("stopReason", ""))
            output = response.get("hookSpecificOutput") or {}
            if output.get("permissionDecision") == "deny" and self.deny is None:
                self.deny = str(output.get("permissionDecisionReason", ""))


class ScriptedCLI(Transport):  # type: ignore[misc]
    def __init__(
        self,
        steps: list[Any],
        *,
        server: str = "support",
        tokens_in: int = 20_000,
        tokens_out: int = 500,
        sleep: float = 0.0,
    ) -> None:
        self.steps = list(steps)
        self.server = server  # the MCP server the tools are on: they are mcp__<server>__<tool>
        cached = tokens_in // 2
        # Anthropic reports input_tokens without the cache reads.
        self.usage = {
            "input_tokens": tokens_in - cached,
            "cache_read_input_tokens": cached,
            "output_tokens": tokens_out,
        }
        self.sleep = sleep
        self.connected = False
        self.callbacks: dict[str, list[str]] = {}  # hook event -> callback IDs
        self.prompts: list[str] = []
        self._out: asyncio.Queue[Any] = asyncio.Queue()
        self._waiting: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._turn = asyncio.Lock()
        self._ids = itertools.count(1)
        self._mcp_ready = False
        self._last_result = "nothing"

    # --- Transport --------------------------------------------------------------------------

    async def connect(self) -> None:
        self.connected = True

    def is_ready(self) -> bool:
        return self.connected

    async def write(self, data: str) -> None:
        for line in data.splitlines():
            if line.strip():
                self._receive(json.loads(line))

    def read_messages(self) -> AsyncIterator[dict[str, Any]]:
        return self._read()

    async def _read(self) -> AsyncIterator[dict[str, Any]]:
        while True:
            item = await self._out.get()
            if item is _END:
                return
            yield item

    async def end_input(self) -> None:
        """stdin closed: the CLI finishes the turn under way, then exits."""
        async with self._turn:
            pass
        self._out.put_nowait(_END)

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        self._out.put_nowait(_END)

    # --- what the SDK sends -------------------------------------------------------------------

    def _receive(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind == "control_request":
            request = message["request"]
            if request.get("subtype") == "initialize":
                for event, matchers in (request.get("hooks") or {}).items():
                    self.callbacks[event] = [i for m in matchers for i in m["hookCallbackIds"]]
            self._send(
                {
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": message["request_id"],
                        "response": {"commands": []},
                    },
                }
            )
        elif kind == "control_response":
            response = message["response"]
            waiting = self._waiting.pop(response["request_id"], None)
            if waiting is not None and not waiting.done():
                waiting.set_result(response.get("response") or {})
        elif kind == "user":
            content = message["message"]["content"]
            self.prompts.append(content if isinstance(content, str) else json.dumps(content))
            task = asyncio.get_running_loop().create_task(self._play())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    # --- what the CLI sends ---------------------------------------------------------------------

    def _send(self, message: dict[str, Any]) -> None:
        self._out.put_nowait(message)

    async def _request(self, request: dict[str, Any]) -> dict[str, Any]:
        request_id = f"cli-{next(self._ids)}"
        waiting: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._waiting[request_id] = waiting
        self._send({"type": "control_request", "request_id": request_id, "request": request})
        return await waiting

    async def _hook(
        self, event: str, fields: Mapping[str, Any], tool_use_id: str | None = None
    ) -> Decision:
        base = {"session_id": SESSION_ID, "cwd": ".", "hook_event_name": event}
        calls = [
            self._request(
                {
                    "subtype": "hook_callback",
                    "callback_id": callback_id,
                    "input": {**base, **fields},
                    "tool_use_id": tool_use_id,
                }
            )
            for callback_id in self.callbacks.get(event, [])
        ]
        return Decision(list(await asyncio.gather(*calls)))

    async def _mcp(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if not method.startswith("notifications/"):
            message["id"] = next(self._ids)
        request = {"subtype": "mcp_message", "server_name": self.server, "message": message}
        response = await self._request(request)
        reply: dict[str, Any] = response.get("mcp_response") or {}
        return reply

    async def _call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        """Run one tool on the SDK's in-process MCP server: (its text, whether it failed)."""
        if not self._mcp_ready:
            await self._mcp(
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "haltwatch-demo-cli", "version": "0"},
                },
            )
            await self._mcp("notifications/initialized")
            self._mcp_ready = True
        reply = await self._mcp("tools/call", {"name": name, "arguments": arguments})
        if "error" in reply:
            return str(reply["error"].get("message", "")), True
        result = reply.get("result") or {}
        text = "".join(c.get("text", "") for c in result.get("content", []))
        return text, bool(result.get("isError"))

    def _assistant(self, blocks: list[dict[str, Any]]) -> None:
        self._send(
            {
                "type": "assistant",
                "message": {
                    "id": f"msg-{next(self._ids)}",
                    "model": MODEL,
                    "role": "assistant",
                    "content": blocks,
                    "usage": dict(self.usage),
                },
                "parent_tool_use_id": None,
                "session_id": SESSION_ID,
            }
        )

    def _tool_result(self, tool_use_id: str, text: str, is_error: bool) -> None:
        self._last_result = text
        block = {
            "type": "tool_result",
            "tool_use_id": tool_use_id,
            "content": text,
            "is_error": is_error,
        }
        self._send(
            {
                "type": "user",
                "message": {"role": "user", "content": [block]},
                "parent_tool_use_id": None,
                "session_id": SESSION_ID,
            }
        )

    def _result(self, text: str | None, turns: int) -> None:
        self._send(
            {
                "type": "result",
                "subtype": "success",
                "duration_ms": 1,
                "duration_api_ms": 1,
                "is_error": False,
                "num_turns": turns,
                "session_id": SESSION_ID,
                "usage": dict(self.usage),
                "result": text,
            }
        )

    async def _play(self) -> None:
        async with self._turn:
            await self._script()

    async def _script(self) -> None:
        decision = await self._hook("UserPromptSubmit", {"prompt": self.prompts[-1]})
        if decision.stop is not None:
            self._result(decision.stop, 0)
            return
        self._send({"type": "system", "subtype": "init", "session_id": SESSION_ID, "model": MODEL})
        answer: str | None = None
        turns = 0
        for step in self.steps:
            turns += 1
            if self.sleep:
                await asyncio.sleep(self.sleep)
            if isinstance(step, str):
                answer = f"The email tool said: {self._last_result}" if step == QUOTE else step
                self._assistant([{"type": "text", "text": answer}])
                break
            name, arguments = step
            tool = f"mcp__{self.server}__{name}"
            tool_use_id = f"tu-{turns}"
            self._assistant(
                [{"type": "tool_use", "id": tool_use_id, "name": tool, "input": arguments}]
            )
            fields = {"tool_name": tool, "tool_input": dict(arguments), "tool_use_id": tool_use_id}
            decision = await self._hook("PreToolUse", fields, tool_use_id)
            if decision.stop is not None:
                answer = decision.stop
                break
            if decision.deny is not None:
                self._tool_result(tool_use_id, decision.deny, True)
                continue
            text, failed = await self._call_tool(name, arguments)
            if failed:
                await self._hook("PostToolUseFailure", {**fields, "error": text}, tool_use_id)
            else:
                await self._hook("PostToolUse", {**fields, "tool_response": text}, tool_use_id)
            self._tool_result(tool_use_id, text, failed)
        self._result(answer, turns)
