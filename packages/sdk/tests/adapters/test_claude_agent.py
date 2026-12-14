"""The Claude Agent SDK adapter through ScriptedCLI, a control-protocol stand-in for the CLI
whose model reports gpt-4o / openai usage. No CLI runs and nothing touches the network."""

import pytest

pytest.importorskip("claude_agent_sdk")

import asyncio  # noqa: E402
from collections.abc import Iterator, Mapping, Sequence  # noqa: E402
from typing import Any  # noqa: E402

import claude_agent_sdk  # noqa: E402
from claude_agent_sdk import (  # noqa: E402
    AgentDefinition,
    AssistantMessage,
    ClaudeAgentOptions,
    HookMatcher,
    ResultError,
    ResultMessage,
    TextBlock,
    ToolResultBlock,
    UserMessage,
)
from claude_fake import SESSION_ID, ScriptedCLI  # noqa: E402
from contract import *  # noqa: E402, F403
from contract import (  # noqa: E402
    APPROVE,
    LOOKUP,
    Call,
    Result,
    Say,
    Step,
    flushed,
    load_rules,
    named,
    roots,
)

import haltwatch  # noqa: E402
from haltwatch.adapters import claude_agent as adapter  # noqa: E402
from haltwatch.adapters.claude_agent import HaltwatchClient, query  # noqa: E402
from sdk_fakes import FakeServer  # noqa: E402

DEFAULT_AGENT = "support"


def collect_into(result: Result, message: Any) -> None:
    if isinstance(message, AssistantMessage):
        text = "".join(b.text for b in message.content if isinstance(b, TextBlock))
        if text:
            result.answer = text
    elif isinstance(message, UserMessage) and isinstance(message.content, list):
        for block in message.content:
            if isinstance(block, ToolResultBlock):
                result.tool_results.append(str(block.content))


def options_for(agent: str = DEFAULT_AGENT, **changes: Any) -> ClaudeAgentOptions:
    agents = None
    if agent != DEFAULT_AGENT:  # the fake runs the script as the first sub-agent defined
        agents = {agent: AgentDefinition(description=f"The {agent} agent", prompt="Help.")}
    return ClaudeAgentOptions(model="gpt-4o", agents=agents, **changes)


class ClaudeDriver:
    framework = "claude-agent"
    blocks_model_calls = False

    def __init__(self) -> None:
        self.ran: list[tuple[str, dict[str, Any]]] = []
        self.fakes: list[ScriptedCLI] = []

    @property
    def model_calls(self) -> int:
        return sum(fake.model_calls for fake in self.fakes)

    def fake(self, steps: Sequence[Step], **kwargs: Any) -> ScriptedCLI:
        fake = ScriptedCLI(steps, ran=self.ran, **kwargs)
        self.fakes.append(fake)
        return fake

    async def collect(
        self,
        fake: ScriptedCLI | None,
        options: ClaudeAgentOptions,
        summaries: Mapping[str, Any] | None = None,
    ) -> Result:
        result = Result()
        try:
            async for message in query(
                prompt="hi", options=options, transport=fake, summaries=summaries
            ):
                collect_into(result, message)
        except Exception as exc:
            result.error = exc
        return result

    def run(
        self,
        steps: Sequence[Step],
        *,
        summaries: Mapping[str, Any] | None = None,
        agent: str = DEFAULT_AGENT,
    ) -> Result:
        return asyncio.run(self.arun(steps, summaries=summaries, agent=agent))

    async def arun(
        self,
        steps: Sequence[Step],
        *,
        summaries: Mapping[str, Any] | None = None,
        agent: str = DEFAULT_AGENT,
    ) -> Result:
        return await self.collect(self.fake(steps), options_for(agent), summaries)

    def run_concurrently(self, step_lists: Sequence[Sequence[Step]]) -> list[Result]:
        async def main() -> list[Result]:
            return list(await asyncio.gather(*(self.arun(steps) for steps in step_lists)))

        return asyncio.run(main())

    def run_with_cap(self, steps: Sequence[Step]) -> Result:
        """The SDK's own max_budget_usd stops the session: an error_max_budget_usd result,
        then the CLI's non-zero exit."""
        fake = self.fake(steps, subtype="error_max_budget_usd")
        return asyncio.run(self.collect(fake, options_for()))

    def break_hooks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(adapter, "OPTION_FIELDS", (*adapter.OPTION_FIELDS, "missing_field"))


@pytest.fixture
def driver() -> ClaudeDriver:
    return ClaudeDriver()


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[ScriptedCLI]]:
    """With no transport, the SDK builds its subprocess transport from the options: build a
    ScriptedCLI instead, so a test sees the options (and CLI flags) the SDK was given."""
    fakes: list[ScriptedCLI] = []

    def build(*, prompt: Any, options: ClaudeAgentOptions) -> ScriptedCLI:
        fake = ScriptedCLI([Say("Done.")], prompt=prompt, options=options)
        fakes.append(fake)
        return fake

    monkeypatch.setattr(claude_agent_sdk._internal.client, "SubprocessCLITransport", build)
    yield fakes


async def drain(**kwargs: Any) -> Result:
    result = Result()
    try:
        async for message in query(prompt="hi", **kwargs):
            collect_into(result, message)
    except Exception as exc:
        result.error = exc
    return result


def our_timeouts(fake: ScriptedCLI, event: str) -> list[Any]:
    """The timeouts of the matchers Haltwatch added (always the last on each event)."""
    return [fake.callbacks[event][-1][2]]


# --- Claude-only tests ------------------------------------------------------------------------


def test_the_budget_cap_result_becomes_budget_exceeded(
    driver: ClaudeDriver, nr: FakeServer
) -> None:
    result = driver.run_with_cap(LOOKUP)
    error = result.error
    assert isinstance(error, haltwatch.BudgetExceeded)
    assert str(error) == "Stopped by Haltwatch: run budget exhausted (the SDK's budget limit)"
    assert isinstance(error.__cause__, ResultError)
    assert error.__cause__.subtype == "error_max_budget_usd"
    [root] = roots(flushed(nr))
    assert root["attributes"]["haltwatch.run.outcome"] == "stopped"
    assert "run budget exhausted" in root["attributes"]["haltwatch.run.stop_reason"]
    assert root["attributes"]["haltwatch.claude.session_id"] == SESSION_ID


def test_the_cap_is_the_remaining_run_budget(nr: FakeServer, built: list[ScriptedCLI]) -> None:
    nr.set(lease_remaining_usd="0.40")
    result = asyncio.run(drain(options=ClaudeAgentOptions(model="gpt-4o", max_budget_usd=1.0)))
    assert result.error is None and result.answer == "Done."
    [fake] = built
    assert fake.options.max_budget_usd == pytest.approx(0.40)


def test_without_a_run_budget_the_users_cap_stands(
    nr: FakeServer, built: list[ScriptedCLI]
) -> None:
    nr.set(lease_remaining_usd=None)
    assert asyncio.run(drain(options=ClaudeAgentOptions(model="gpt-4o"))).error is None
    assert asyncio.run(drain(options=ClaudeAgentOptions(max_budget_usd=2.0))).error is None
    first, second = built
    assert first.options.max_budget_usd is None
    assert second.options.max_budget_usd == 2.0
    assert "haltwatch.run.outcome" not in roots(flushed(nr))[0]["attributes"]


def test_a_spent_budget_refuses_before_the_cli_is_asked(
    nr: FakeServer, built: list[ScriptedCLI]
) -> None:
    nr.set(lease_remaining_usd="0")
    result = asyncio.run(drain(options=ClaudeAgentOptions(model="gpt-4o", max_budget_usd=5.0)))
    assert isinstance(result.error, haltwatch.BudgetExceeded)
    assert built == []  # no CLI was started
    [root] = roots(flushed(nr))
    assert root["attributes"]["haltwatch.run.outcome"] == "stopped"
    assert "run budget exhausted" in root["attributes"]["haltwatch.run.stop_reason"]


def test_our_hooks_are_added_and_the_users_are_kept(driver: ClaudeDriver, nr: FakeServer) -> None:
    seen: list[str] = []

    async def mine(data: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        seen.append(data["tool_name"])
        return {}

    fake = driver.fake(LOOKUP)
    user = HookMatcher(matcher="lookup_order", hooks=[mine], timeout=5)
    options = options_for(hooks={"PreToolUse": [user]})
    result = asyncio.run(driver.collect(fake, options))
    assert result.error is None and result.answer == "Order A1 has shipped."
    assert seen == ["lookup_order"]
    assert options.hooks == {"PreToolUse": [user]}  # the caller's options are not changed
    [mine_first, ours] = fake.callbacks["PreToolUse"]
    assert mine_first[0] == "lookup_order" and mine_first[2] == 5
    assert ours[0] is None
    assert set(fake.callbacks) == set(adapter.HOOK_EVENTS)
    assert len(named(flushed(nr), "execute_tool lookup_order")) == 1


def test_built_in_tools_are_gated(driver: ClaudeDriver, nr: FakeServer) -> None:
    load_rules(nr, {"pattern": "Bash", "action": "deny", "timeout_s": 600})
    fake = driver.fake([Call("Bash", {"command": "ls"}), Say("I can't run that.")])
    result = asyncio.run(driver.collect(fake, options_for()))
    assert result.error is None and driver.ran == []
    denials = [
        r["hookSpecificOutput"] for event, r in fake.responses if event == "PreToolUse" and r
    ]
    assert denials == [
        {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "Blocked by Haltwatch: the rule 'Bash' denies Bash",
        }
    ]
    [tool] = named(flushed(nr), "execute_tool Bash")
    assert tool["attributes"]["error.type"] == "ToolDenied"


def test_an_error_result_closes_the_run_as_failed(driver: ClaudeDriver, nr: FakeServer) -> None:
    fake = driver.fake([Say("Partial.")], subtype="error_during_execution")
    result = asyncio.run(driver.collect(fake, options_for()))
    assert isinstance(result.error, ResultError)  # not ours: it propagates unchanged
    assert haltwatch.stopped_by(result.error) is None
    [root] = roots(flushed(nr))
    assert root["attributes"]["error.type"] == "ResultError"
    assert "haltwatch.run.outcome" not in root["attributes"]


def test_cache_tokens_are_normalised(driver: ClaudeDriver, nr: FakeServer) -> None:
    usage = {
        "input_tokens": 1000,
        "output_tokens": 100,
        "cache_read_input_tokens": 200,
        "cache_creation_input_tokens": 50,
    }
    fake = driver.fake([Say("Hi.")], model="claude-haiku-5-5", usage=usage)
    assert asyncio.run(driver.collect(fake, options_for())).error is None
    [model] = named(flushed(nr), "chat claude-haiku-5-5")
    attributes = model["attributes"]
    assert attributes["gen_ai.provider.name"] == "anthropic"
    assert attributes["gen_ai.usage.input_tokens"] == "1250"
    assert attributes["gen_ai.usage.output_tokens"] == "100"
    assert attributes["gen_ai.usage.cache_read.input_tokens"] == "200"
    assert attributes["gen_ai.usage.cache_creation.input_tokens"] == "50"


def test_a_reply_split_into_frames_counts_once(driver: ClaudeDriver, nr: FakeServer) -> None:
    fake = driver.fake([Call("lookup_order", {"order_id": "A1"}), Say("Done.")], split=True)
    assert asyncio.run(driver.collect(fake, options_for())).error is None
    assert len(named(flushed(nr), "chat gpt-4o")) == 2


def test_a_split_reply_records_its_largest_usage(driver: ClaudeDriver, nr: FakeServer) -> None:
    early = {"input_tokens": 1000, "output_tokens": 1}  # snapshotted before message_delta
    final = {"input_tokens": 1000, "output_tokens": 100}
    fake = driver.fake([Say("Hi.")], frame_usages=[early, final])
    result = asyncio.run(driver.collect(fake, options_for()))
    assert result.error is None and result.answer == "Hi."
    [model] = named(flushed(nr), "chat gpt-4o")
    assert model["attributes"]["gen_ai.usage.input_tokens"] == "1000"
    assert model["attributes"]["gen_ai.usage.output_tokens"] == "100"


def test_a_smaller_later_frame_does_not_lower_the_usage(
    driver: ClaudeDriver, nr: FakeServer
) -> None:
    fake = driver.fake(
        [Say("Hi.")],
        frame_usages=[
            {"input_tokens": 1000, "output_tokens": 100},
            {"input_tokens": 1000, "output_tokens": 3},
        ],
    )
    assert asyncio.run(driver.collect(fake, options_for())).error is None
    [model] = named(flushed(nr), "chat gpt-4o")
    assert model["attributes"]["gen_ai.usage.output_tokens"] == "100"


def test_a_pending_turn_that_never_comes_releases_nothing(
    driver: ClaudeDriver, nr: FakeServer
) -> None:
    before = haltwatch.stats()["internal_errors"]
    # The session ends right after the tool: the turn checked at PreToolUse never happens.
    fake = driver.fake([Call("lookup_order", {"order_id": "A1"})])
    assert asyncio.run(driver.collect(fake, options_for())).error is None
    spans = flushed(nr)
    [model] = named(spans, "chat gpt-4o")  # only the call that happened
    assert model["attributes"]["gen_ai.usage.input_tokens"] == "1000"
    [root] = roots(spans)
    assert "haltwatch.run.outcome" not in root["attributes"]
    assert haltwatch.stats()["internal_errors"] == before


def test_the_client_runs_one_run_per_prompt(nr: FakeServer) -> None:
    fake = ScriptedCLI(LOOKUP)

    async def main() -> list[Result]:
        results = []
        async with HaltwatchClient(options=options_for(), transport=fake) as client:
            for prompt in ("Where is A1?", "And again?"):
                result = Result()
                await client.query(prompt)
                async for message in client.receive_response():
                    collect_into(result, message)
                    if isinstance(message, ResultMessage):
                        assert message.session_id == SESSION_ID
                results.append(result)
        return results

    results = asyncio.run(main())
    assert [r.answer for r in results] == ["Order A1 has shipped."] * 2
    spans = flushed(nr)
    found = roots(spans)
    assert len(found) == 2 and len({r["trace_id"] for r in found}) == 2
    assert {r["attributes"]["haltwatch.claude.session_id"] for r in found} == {SESSION_ID}
    for root in found:
        models = [s for s in named(spans, "chat gpt-4o") if s["trace_id"] == root["trace_id"]]
        assert len(models) == 2
    assert len(nr.bodies("/v1/runs")) == 2


def test_the_client_raises_a_hook_stop_after_the_response(nr: FakeServer) -> None:
    fake = ScriptedCLI(LOOKUP)

    async def main() -> BaseException | None:
        async with HaltwatchClient(options=options_for(), transport=fake) as client:
            nr.set(status="killed")
            api_controller = haltwatch.api._controller
            assert api_controller is not None
            api_controller.poll_once()
            try:
                await client.query("Where is A1?")
                async for _ in client.receive_response():
                    pass
            except haltwatch.HaltwatchStop as stop:
                return stop
        return None

    assert isinstance(asyncio.run(main()), haltwatch.AgentKilled)
    assert fake.ran == []


def test_the_hook_timeout_covers_the_approval_timeout(driver: ClaudeDriver, nr: FakeServer) -> None:
    fake = driver.fake([Say("Hi.")])
    assert asyncio.run(driver.collect(fake, options_for())).error is None
    for event in adapter.HOOK_EVENTS:
        assert our_timeouts(fake, event) == [630]  # no approval rule: 600 s, plus 30
    load_rules(nr, {**APPROVE, "timeout_s": 1200})
    fake = driver.fake([Say("Hi.")])
    assert asyncio.run(driver.collect(fake, options_for())).error is None
    assert our_timeouts(fake, "PreToolUse") == [1230]


def test_an_abandoned_stream_closes_its_run(driver: ClaudeDriver, nr: FakeServer) -> None:
    async def main() -> None:
        stream = query(prompt="hi", options=options_for(), transport=driver.fake(LOOKUP))
        async for message in stream:
            if isinstance(message, AssistantMessage):
                break
        await stream.aclose()  # type: ignore[attr-defined]

    asyncio.run(main())
    [root] = roots(flushed(nr))
    assert "haltwatch.run.outcome" not in root["attributes"]


def test_a_slow_reader_keeps_each_reply_on_its_turn(driver: ClaudeDriver, nr: FakeServer) -> None:
    """PreToolUse runs in its own task and can overtake the stream: the reply that asked for
    the tool still settles the turn checked before it, and the next reply the next turn."""

    async def main() -> None:
        stream = query(prompt="hi", options=options_for(), transport=driver.fake(LOOKUP))
        async for _ in stream:
            await asyncio.sleep(0.05)  # the hook answers before this reader sees the reply

    asyncio.run(main())
    models = named(flushed(nr), "chat gpt-4o")
    assert len(models) == 2
    for model in models:
        assert str(model["attributes"]["haltwatch.lease.id"]).startswith("lease-")
        assert model["attributes"]["gen_ai.usage.input_tokens"] == "1000"


def test_a_failed_tool_span_names_the_error_type(driver: ClaudeDriver, nr: FakeServer) -> None:
    fake = driver.fake([Call("fail_order", {"order_id": "A1"}), Say("Sorry.")])
    assert asyncio.run(driver.collect(fake, options_for())).error is None
    [tool] = named(flushed(nr), "execute_tool fail_order")
    assert tool["attributes"]["error.type"] == "ValueError"


def kill(nr: FakeServer) -> None:
    nr.set(status="killed")
    controller = haltwatch.api._controller
    assert controller is not None
    controller.poll_once()


def test_a_kill_at_a_tool_call_also_denies_the_tool(driver: ClaudeDriver, nr: FakeServer) -> None:
    fake = driver.fake(LOOKUP, before_call=lambda: kill(nr))
    result = asyncio.run(driver.collect(fake, options_for()))
    assert isinstance(result.error, haltwatch.AgentKilled)
    assert driver.ran == []
    [ours] = [r for event, r in fake.responses if event == "PreToolUse"]
    assert ours["continue"] is False and ours["stopReason"] == str(result.error)
    assert ours["hookSpecificOutput"] == {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": str(result.error),
    }


def test_a_stop_with_no_result_frame_still_stops_the_run(
    driver: ClaudeDriver, nr: FakeServer
) -> None:
    fake = driver.fake(LOOKUP, before_call=lambda: kill(nr), result_after_stop=False)
    result = asyncio.run(driver.collect(fake, options_for()))
    assert isinstance(result.error, haltwatch.AgentKilled)
    [root] = roots(flushed(nr))
    assert root["attributes"]["haltwatch.run.outcome"] == "stopped"


def test_the_client_stop_with_no_result_frame_still_stops_the_run(nr: FakeServer) -> None:
    fake = ScriptedCLI(LOOKUP, before_call=lambda: kill(nr), result_after_stop=False)

    async def main() -> BaseException | None:
        async with HaltwatchClient(options=options_for(), transport=fake) as client:
            await client.query("Where is A1?")
            try:
                async for _ in client.receive_response():
                    pass
            except haltwatch.HaltwatchStop as stop:
                return stop
        return None

    assert isinstance(asyncio.run(main()), haltwatch.AgentKilled)
    [root] = roots(flushed(nr))
    assert root["attributes"]["haltwatch.run.outcome"] == "stopped"


class BrokenCLI(ScriptedCLI):
    async def connect(self) -> None:
        raise RuntimeError("the CLI didn't start")


def test_a_failed_connect_closes_the_prompts_run(nr: FakeServer) -> None:
    async def main() -> None:
        client = HaltwatchClient(options=options_for(), transport=BrokenCLI([Say("Hi.")]))
        with pytest.raises(RuntimeError, match="didn't start"):
            await client.connect("hi")

    asyncio.run(main())
    [root] = roots(flushed(nr))
    assert root["attributes"]["error.type"] == "RuntimeError"
