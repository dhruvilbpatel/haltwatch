"""A scripted stand-in for the Claude Code CLI, for tests only. It mirrors the control
protocol of claude-agent-sdk 0.2.168: it answers the SDK's `initialize` control request
(recording the hook callback IDs per event), and sends hooks as `hook_callback` control
requests, all matchers of one event at once, as the CLI does. Nothing here runs a CLI or
touches the network.

Each prompt the SDK writes replays the script: a `UserPromptSubmit` hook first, then a `system`
init message, then the steps.
`Call` sends an `assistant` tool_use message and a `PreToolUse` hook; when the hooks allow it,
the tool runs and `PostToolUse` (or `PostToolUseFailure`) follows. `Say` sends an `assistant`
text message and ends the turn with a `result` message. A `result` whose subtype isn't
"success" is an error result, and the stream then fails the way the CLI's non-zero exit does.
"""

import asyncio
import itertools
import json
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from typing import Any

from claude_agent_sdk import ProcessError, Transport
from contract import Call, Say, Step

SESSION_ID = "session-1"


def lookup_order(order_id: str) -> str:
    return "shipped"


def send_email(to: str, subject: str = "", api_key: str = "") -> str:
    return f"sent to {to}"


def fail_order(order_id: str) -> str:
    raise ValueError("no such order")


def bash(command: str) -> str:
    return "ok"


TOOLS: dict[str, Callable[..., str]] = {
    "lookup_order": lookup_order,
    "send_email": send_email,
    "fail_order": fail_order,
    "Bash": bash,
}
USAGE = {"input_tokens": 1000, "output_tokens": 100}

_END = object()  # stdout closed: the stream ends
_EXIT = object()  # the CLI exited non-zero after an error result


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


class ScriptedCLI(Transport):  # type: ignore[misc, unused-ignore]
    def __init__(
        self,
        steps: Sequence[Step] = (),
        *,
        model: str = "gpt-4o",
        subtype: str = "success",
        usage: Mapping[str, int] | None = None,
        split: bool = False,
        frame_usages: Sequence[Mapping[str, int]] = (),
        tools: Mapping[str, Callable[..., str]] | None = None,
        ran: list[tuple[str, dict[str, Any]]] | None = None,
        prompt: Any = None,
        options: Any = None,
        before_call: Callable[[], None] | None = None,
        result_after_stop: bool = True,
    ) -> None:
        self.steps = list(steps)
        self.model = model
        self.subtype = subtype
        self.usage = dict(usage or USAGE)
        self.split = split  # a text reply comes as two assistant frames with one message id
        # Extra frames of each reply, with no content and these usage snapshots (a stream that
        # snapshots usage before the reply's final message_delta).
        self.frame_usages = [dict(u) for u in frame_usages]
        self.tools = dict(tools or TOOLS)
        self.ran: list[tuple[str, dict[str, Any]]] = ran if ran is not None else []
        self.options = options  # what the SDK built this transport with (subprocess path)
        self.before_call = before_call  # runs before each PreToolUse hook is sent
        self.result_after_stop = result_after_stop  # False: a hook stop ends stdout, no result
        self.model_calls = 0
        self.connected = False
        self.initialize: dict[str, Any] | None = None
        self.callbacks: dict[str, list[tuple[str | None, list[str], Any]]] = {}
        self.responses: list[tuple[str, dict[str, Any]]] = []
        self.prompts: list[str] = []
        self._out: asyncio.Queue[Any] = asyncio.Queue()
        self._waiting: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._turn = asyncio.Lock()
        self._ids = itertools.count(1)
        self._exited = False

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
            if item is _EXIT:
                raise ProcessError("Command failed with exit code 1", exit_code=1)
            yield item

    async def end_input(self) -> None:
        """stdin closed: the CLI finishes the turn under way, then exits."""
        async with self._turn:
            pass
        if not self._exited:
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
                self.initialize = request
                for event, matchers in (request.get("hooks") or {}).items():
                    self.callbacks[event] = [
                        (m.get("matcher"), list(m["hookCallbackIds"]), m.get("timeout"))
                        for m in matchers
                    ]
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

    def _base(self, event: str) -> dict[str, Any]:
        return {
            "session_id": SESSION_ID,
            "transcript_path": "/tmp/transcript.jsonl",
            "cwd": "/tmp",
            "hook_event_name": event,
        }

    async def _hook(
        self,
        event: str,
        fields: Mapping[str, Any],
        *,
        tool: str | None = None,
        tool_use_id: str | None = None,
    ) -> Decision:
        calls = []
        for matcher, callback_ids, _ in self.callbacks.get(event, []):
            if matcher and tool is not None and not re.fullmatch(matcher, tool):
                continue
            for callback_id in callback_ids:
                calls.append(self._callback(event, callback_id, fields, tool_use_id))
        return Decision(list(await asyncio.gather(*calls)))

    async def _callback(
        self, event: str, callback_id: str, fields: Mapping[str, Any], tool_use_id: str | None
    ) -> dict[str, Any]:
        request_id = f"cli-{next(self._ids)}"
        waiting: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._waiting[request_id] = waiting
        self._send(
            {
                "type": "control_request",
                "request_id": request_id,
                "request": {
                    "subtype": "hook_callback",
                    "callback_id": callback_id,
                    "input": {**self._base(event), **fields},
                    "tool_use_id": tool_use_id,
                },
            }
        )
        response = await waiting
        self.responses.append((event, response))
        return response

    def _assistant(self, blocks: list[dict[str, Any]]) -> None:
        self.model_calls += 1
        message_id = f"msg-{next(self._ids)}"
        frames = [[block] for block in blocks] if self.split else [blocks]
        usages = [dict(self.usage)] * len(frames)
        if self.frame_usages:
            frames += [[] for _ in self.frame_usages[1:]]
            usages = [self.frame_usages[0]] * (len(frames) - len(self.frame_usages) + 1)
            usages += self.frame_usages[1:]
        for content, usage in zip(frames, usages, strict=True):
            self._send(
                {
                    "type": "assistant",
                    "message": {
                        "id": message_id,
                        "model": self.model,
                        "role": "assistant",
                        "content": content,
                        "usage": dict(usage),
                    },
                    "parent_tool_use_id": None,
                    "session_id": SESSION_ID,
                }
            )

    def _tool_result(self, tool_use_id: str, text: str, is_error: bool) -> None:
        self._send(
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_use_id,
                            "content": text,
                            "is_error": is_error,
                        }
                    ],
                },
                "parent_tool_use_id": None,
                "session_id": SESSION_ID,
            }
        )

    def _result(self, text: str | None, turns: int) -> None:
        is_error = self.subtype != "success"
        self._send(
            {
                "type": "result",
                "subtype": self.subtype,
                "duration_ms": 1,
                "duration_api_ms": 1,
                "is_error": is_error,
                "num_turns": turns,
                "session_id": SESSION_ID,
                "total_cost_usd": 0.0125,
                "usage": dict(self.usage),
                "result": text,
            }
        )
        if is_error:
            self._exited = True
            self._out.put_nowait(_EXIT)

    async def _play(self) -> None:
        async with self._turn:
            await self._script()

    async def _script(self) -> None:
        agents = (self.initialize or {}).get("agents") or {}
        agent = next(iter(agents), None)
        sub = {"agent_id": "agent-1", "agent_type": agent} if agent else {}
        decision = await self._hook("UserPromptSubmit", {"prompt": self.prompts[-1]})
        if decision.stop is not None:
            self._result(decision.stop, 0)
            return
        self._send(
            {"type": "system", "subtype": "init", "session_id": SESSION_ID, "model": self.model}
        )
        if agent:
            await self._hook("SubagentStart", sub)
        answer: str | None = None
        turns = 0
        for step in self.steps:
            turns += 1
            if isinstance(step, Say):
                answer = step.text
                self._assistant([{"type": "text", "text": step.text}])
                break
            assert isinstance(step, Call)
            tool_use_id = f"tu-{turns}"
            self._assistant(
                [{"type": "tool_use", "id": tool_use_id, "name": step.name, "input": step.args}]
            )
            fields = {"tool_name": step.name, "tool_input": dict(step.args), **sub}
            if self.before_call is not None:
                self.before_call()
            decision = await self._hook(
                "PreToolUse",
                {**fields, "tool_use_id": tool_use_id},
                tool=step.name,
                tool_use_id=tool_use_id,
            )
            if decision.stop is not None:
                if not self.result_after_stop:
                    self._exited = True
                    self._out.put_nowait(_END)
                    return
                answer = decision.stop
                break
            if decision.deny is not None:
                self._tool_result(tool_use_id, decision.deny, True)
                continue
            self.ran.append((step.name, dict(step.args)))
            try:
                output = self.tools[step.name](**step.args)
            except Exception as exc:
                await self._hook(
                    "PostToolUseFailure",
                    {**fields, "tool_use_id": tool_use_id, "error": f"{type(exc).__name__}: {exc}"},
                    tool=step.name,
                    tool_use_id=tool_use_id,
                )
                self._tool_result(tool_use_id, str(exc), True)
                continue
            await self._hook(
                "PostToolUse",
                {**fields, "tool_use_id": tool_use_id, "tool_response": output},
                tool=step.name,
                tool_use_id=tool_use_id,
            )
            self._tool_result(tool_use_id, output, False)
        if agent:
            await self._hook("SubagentStop", {**sub, "stop_hook_active": False})
        self._result(answer, turns)
