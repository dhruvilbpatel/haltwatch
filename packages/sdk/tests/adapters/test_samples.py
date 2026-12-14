"""Each sample agent's scenarios, offline with its fake model and the SDK's fake transport
(the NFR's integration test per adapter). A sample is skipped when its framework isn't
installed in this environment."""

import asyncio
import importlib.util
import os
import sys
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import pytest
from contract import APPROVE, BUDGET

from haltwatch.exporter import set_framework
from sdk_fakes import FakeServer

REPO = Path(__file__).resolve().parents[4]
# sample folder -> (the module its framework installs, the framework key it registers)
SAMPLES = {
    "langgraph": ("langchain", "langgraph"),
    "pydantic_ai": ("pydantic_ai", "pydantic-ai"),
    "openai_agents": ("agents", "openai-agents"),
    "google_adk": ("google.adk", "google-adk"),
    "crewai": ("crewai", "crewai"),
    "claude_agent": ("claude_agent_sdk", "claude-agent"),
}
# the key variable --real asks for, where it isn't OPENAI_API_KEY
KEYS = {"google_adk": "GOOGLE_API_KEY", "claude_agent": "ANTHROPIC_API_KEY"}
# the email tool's name as the framework reports it, where it isn't send_email (the Claude
# Agent SDK names an in-process MCP server's tools mcp__<server>__<tool>)
EMAIL_TOOLS = {"claude_agent": "mcp__support__send_email"}

# CrewAI reads these when it is imported: no telemetry or tracing leaves the test process.
os.environ.update(
    CREWAI_DISABLE_TELEMETRY="true", OTEL_SDK_DISABLED="true", CREWAI_TRACING_ENABLED="false"
)

# The third-party warnings the adapter tests also filter (ADK 2.12 and CrewAI 1.15 emit them
# while the sample builds its agent).
pytestmark = [
    pytest.mark.filterwarnings(r"ignore:\[EXPERIMENTAL\] feature:UserWarning"),
    pytest.mark.filterwarnings("ignore:function_calling_llm is deprecated:DeprecationWarning"),
    pytest.mark.filterwarnings("ignore:deprecated$:DeprecationWarning"),
]


def load(sample: str) -> ModuleType:
    pytest.importorskip(SAMPLES[sample][0])
    folder = REPO / "examples" / "demo-agents" / sample
    sys.modules.pop("fake_model", None)  # every sample has its own fake_model.py
    sys.path.insert(0, str(folder))
    try:
        spec = importlib.util.spec_from_file_location(f"sample_{sample}", folder / "agent.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(folder))
        sys.modules.pop("fake_model", None)


@pytest.fixture(autouse=True)
def event_loop_for_pydantic_ai(request: pytest.FixtureRequest) -> Iterator[None]:
    """Pydantic AI's run_sync asks asyncio for the current loop; with none set, Python 3.12 warns
    and leaves the loop it makes unclosed. A loop of its own per test keeps -W error quiet."""
    callspec = getattr(request.node, "callspec", None)
    if callspec is None or callspec.params.get("sample") != "pydantic_ai":
        yield
        return
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        yield
    finally:
        asyncio.set_event_loop(None)
        loop.close()


@pytest.fixture
def fake() -> Iterator[FakeServer]:
    yield FakeServer()
    set_framework("python", None)


def run(sample: str, fake: FakeServer, *args: str) -> int:
    code: int = load(sample).main(list(args), transport=fake, api_key="hwk_test")
    return code


def approve_email(sample: str) -> dict[str, object]:
    return {**APPROVE, "pattern": EMAIL_TOOLS.get(sample, APPROVE["pattern"])}


@pytest.mark.parametrize("sample", sorted(SAMPLES))
def test_the_run_scenario_answers_and_reports_a_run(
    sample: str, fake: FakeServer, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(sample, fake, "--scenario", "run") == 0
    assert "Order A1 has shipped." in capsys.readouterr().out
    [start] = fake.bodies("/v1/runs")
    assert start["trigger"] == SAMPLES[sample][1]
    assert fake.bodies("/v1/agents")[-1]["framework"] == SAMPLES[sample][1]


@pytest.mark.parametrize("sample", sorted(SAMPLES))
def test_the_budget_scenario_is_stopped(
    sample: str, fake: FakeServer, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.set(deny=BUDGET)
    assert run(sample, fake, "--scenario", "budget") == 3
    assert "stopped: Stopped by Haltwatch: run budget exhausted" in capsys.readouterr().out


@pytest.mark.parametrize("sample", sorted(SAMPLES))
def test_the_budget_scenario_trips_a_real_budget(
    sample: str, fake: FakeServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """No scripted deny: each lease grants 0.0001 USD, and the fake denies once the spend the
    SDK reports exceeds it. The scenario's scripted usage, priced, must get there."""
    fake.set(lease_amount_usd="0.0001", deny_after_usd="0.0001")
    assert run(sample, fake, "--scenario", "budget") == 3
    assert "stopped: Stopped by Haltwatch: run budget exhausted" in capsys.readouterr().out
    reported = [b["reported_consumed_usd"] for b in fake.bodies("/v1/control/lease")[1:]]
    assert reported and Decimal(reported[-1]) > Decimal("0.0001")


@pytest.mark.parametrize("sample", sorted(SAMPLES))
def test_an_approved_email_is_sent(
    sample: str, fake: FakeServer, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.set(
        rules_version=1, rules=[approve_email(sample)], approval_create=fake.approval("approved")
    )
    assert run(sample, fake, "--scenario", "approval") == 0
    assert "sent to client@acme.com" in capsys.readouterr().out
    [create] = fake.bodies("/v1/control/approvals")
    assert create["preview"] == {"summary": "Email to client@acme.com: Invoice overdue"}


@pytest.mark.parametrize("sample", sorted(SAMPLES))
def test_a_denied_email_is_quoted_and_the_run_finishes(
    sample: str, fake: FakeServer, capsys: pytest.CaptureFixture[str]
) -> None:
    reason = "Denied by bob@example.com: wrong recipient"
    fake.set(
        rules_version=1,
        rules=[approve_email(sample)],
        approval_create=fake.approval("denied", reason=reason),
    )
    assert run(sample, fake, "--scenario", "approval") == 0
    out = capsys.readouterr().out
    assert f"The email tool said: {reason}" in out
    assert "sent to" not in out


@pytest.mark.parametrize("sample", sorted(SAMPLES))
def test_real_mode_without_a_key_explains_and_exits_2(
    sample: str,
    fake: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    key = KEYS.get(sample, "OPENAI_API_KEY")
    monkeypatch.delenv(key, raising=False)
    assert run(sample, fake, "--real") == 2
    assert key in capsys.readouterr().err
