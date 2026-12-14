"""F3: LangGraph/LangChain, CrewAI, OpenAI Agents SDK, Pydantic AI, Google ADK and Claude
Agent SDK each have a working sample agent that reports runs and honours budgets and
approvals.

Each of the six samples runs four times in the agents image, each time as a new agent:
`run`, `budget` (a run budget made first), and `approval` twice (a "Needs approval" rule made
first), once approved and once denied by a fake-Telegram tap. A denial is checked through the
API, as the run's denied tool span and the request's reason, and in the sample's output,
because the model is told; never through the exit code, which is 0 either way.

The six samples run side by side (one thread each, the four scenarios in turn), and the rows
are recorded afterwards in a fixed order.
"""

import secrets
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from conftest import (
    Dashboard,
    FakeTelegram,
    Record,
    Rows,
    RunSample,
    StartSample,
    wait_for,
)

pytestmark = pytest.mark.acceptance
ID = "F3"
SAMPLES = ("langgraph", "crewai", "openai_agents", "pydantic_ai", "google_adk", "claude_agent")
FRAMEWORK = {
    "langgraph": "langgraph",
    "crewai": "crewai",
    "openai_agents": "openai-agents",
    "pydantic_ai": "pydantic-ai",
    "google_adk": "google-adk",
    "claude_agent": "claude-agent",
}
# The Claude Agent SDK names an in-process MCP tool mcp__<server>__<tool> (guide 20.3).
EMAIL_TOOL = {"claude_agent": "mcp__support__send_email"}
RUN_BUDGET = "1.00"  # in the workspace's currency: a few of the fake models' calls
APPROVAL_TIMEOUT_S = 300  # long enough that no approval here expires (F11 checks expiry)
SAMPLE_TIMEOUT = 240
SENT = "sent to client@acme.com"  # what the sample's send_email prints and returns
SAID = "The email tool said: "  # the fake model quotes the tool result in its answer
HOW = {
    "run": "`--scenario run`: exit 0, a finished run with model and tool calls, and the "
    "framework detected on the agent",
    "budget": "`--scenario budget` under a run budget made first in the dashboard API: "
    "exit 3 (stopped by Haltwatch) and a budget incident naming that budget",
    "approved": "`--scenario approval` under a send_email Needs-approval rule: the request is "
    "approved by a fake-Telegram tap, and the tool runs",
    "denied": "`--scenario approval`, denied by a fake-Telegram tap: the run's tool span is "
    "denied with the request's reason, and that text reached the model",
}
SCENARIOS = tuple(HOW)


def email_tool(sample: str) -> str:
    return EMAIL_TOOL.get(sample, "send_email")


class Cases:
    """The four scenarios of one sample, each as its own new agent."""

    def __init__(
        self,
        sample: str,
        suffix: str,
        dash: Dashboard,
        tg: FakeTelegram,
        run_sample: RunSample,
        start_sample: StartSample,
    ) -> None:
        self.sample, self.suffix = sample, suffix
        self.dash, self.tg = dash, tg
        self.run_sample, self.start_sample = run_sample, start_sample

    def name(self, scenario: str) -> str:
        return f"f3-{self.sample.replace('_', '-')}-{scenario}-{self.suffix}"

    def args(self, scenario: str, agent: str) -> tuple[str, ...]:
        flag = "approval" if scenario in ("approved", "denied") else scenario
        return ("--", "--scenario", flag, "--agent", agent)

    def finished_run(self, agent_id: str) -> dict[str, Any]:
        """The agent's one run, once it has ended (its spans are flushed at exit)."""

        def ended() -> dict[str, Any] | None:
            runs = self.dash.runs(agent_id)
            return runs[0] if runs and runs[0]["status"] != "running" else None

        run: dict[str, Any] = wait_for(ended, 20, 0.5, "the run's end")
        return run

    def run(self) -> str:
        agent = self.name("run")
        done = self.run_sample(self.sample, *self.args("run", agent), timeout=SAMPLE_TIMEOUT)
        assert done.returncode == 0, f"exit {done.returncode}: {done.stdout[-300:]}"
        found = wait_for(lambda: self.dash.agent(agent), 10, 0.5, f"agent {agent}")
        run = self.finished_run(found["id"])
        found = self.dash.agent_by_id(found["id"])
        assert run["status"] == "succeeded", f"run {run['id']} is {run['status']}"
        assert run["model_calls"] >= 1 and run["tool_calls"] >= 1, run
        assert found["framework"] == FRAMEWORK[self.sample], f"framework {found['framework']}"
        return (
            f"{agent}: exit 0; run {run['id']} succeeded with {run['model_calls']} model and "
            f"{run['tool_calls']} tool calls, {run['cost_usd']} USD; framework "
            f"{found['framework']} {found['framework_version']}, SDK {found['sdk_version']}"
        )

    def budget(self) -> str:
        agent = self.name("budget")
        agent_id = self.dash.register(agent)
        budget = self.dash.post(
            "/budgets",
            {"agent_id": agent_id, "period": "run", "limit": RUN_BUDGET,
             "action_on_exceed": "stop_run"},
        )  # fmt: skip
        done = self.run_sample(self.sample, *self.args("budget", agent), timeout=SAMPLE_TIMEOUT)
        stopped = next((s for s in done.stdout.splitlines() if s.startswith("stopped:")), "")
        assert done.returncode == 3, f"exit {done.returncode}: {done.stdout[-300:]}"
        assert stopped, "no 'stopped:' line in the output"
        incident = wait_for(
            lambda: self.dash.incidents(agent_id, "budget_exceeded"), 20, 0.5, "the incident"
        )[0]
        detail = self.dash.incident(incident["id"])
        assert detail["budget"] is not None and detail["budget"]["id"] == budget["id"], detail
        run = self.finished_run(agent_id)
        return (
            f"{agent}: exit 3, {stopped!r}; incident {incident['id']} "
            f"({incident['severity']}, {incident['summary']!r}) names budget {budget['id']} "
            f"(run, {budget['limit']} {budget['currency']}); run {run['status']} after "
            f"{run['model_calls']} model calls, {run['cost_usd']} USD"
        )

    def approval(self, decision: str) -> str:
        agent = self.name(decision)
        tool = email_tool(self.sample)
        agent_id = self.dash.register(agent)
        self.dash.post(
            f"/agents/{agent_id}/tool-rules",
            {"pattern": tool, "action": "approve", "timeout_s": APPROVAL_TIMEOUT_S},
        )
        live = self.start_sample(self.sample, *self.args(decision, agent))
        try:
            request = wait_for(
                lambda: self.dash.approvals(agent_id, "pending"), 120, 0.5, "the approval"
            )[0]
            label = "Approve" if decision == "approved" else "Deny"
            message = self.tg.tap_label(request["id"], label)
            code = live.wait(SAMPLE_TIMEOUT)
        finally:
            live.stop()
        assert code == 0, f"exit {code}: {live.output()}"
        final = self.dash.get(f"/approvals/{request['id']}")["approval"]
        assert final["status"] == decision, f"request {request['id']} is {final['status']}"
        assert final["decided_via"] == "telegram", final["decided_via"]
        run = self.finished_run(agent_id)
        spans = [
            s for s in self.dash.run(run["id"])["spans"]
            if s["kind"] == "tool" and s["tool_name"] == tool
        ]  # fmt: skip
        assert len(spans) == 1, f"{len(spans)} {tool} spans in run {run['id']}"
        span, attrs = spans[0], spans[0]["attributes"]
        assert attrs.get("haltwatch.approval.id") == request["id"], attrs
        assert attrs.get("haltwatch.approval.status") == decision, attrs
        tapped = f"tapped {label} on Telegram message {message['message_id']}"
        if decision == "approved":
            assert span["status"] == "ok", f"span {span['span_id']} is {span['status']}"
            assert live.line(SENT) is not None, f"the tool didn't run: {live.output()}"
            return (
                f"{agent}: request {request['id']} ({tool}) {tapped}; approved via telegram; "
                f"tool span {span['span_id']} ok with approval.status=approved; output "
                f"{SENT!r}; exit 0"
            )
        reason = final["reason"] or ""
        said = live.line(SAID)
        assert span["status"] == "error", f"span {span['span_id']} is {span['status']}"
        assert attrs.get("error.type") == "ToolDenied", attrs
        assert reason.startswith("Denied by ") and reason.endswith(" on Telegram"), reason
        assert said is not None and reason in said.text, f"the model wasn't told: {live.output()}"
        assert live.line(SENT) is None, "the tool ran after a denial"
        return (
            f"{agent}: request {request['id']} ({tool}) {tapped}; denied via telegram, reason "
            f"{reason!r}; tool span {span['span_id']} error, error.type=ToolDenied, "
            f"approval.status=denied; the model's answer {said.text.strip()!r}; tool never "
            "ran; exit 0"
        )

    def all(self) -> dict[str, str | BaseException]:
        steps: dict[str, Callable[[], str]] = {
            "run": self.run,
            "budget": self.budget,
            "approved": lambda: self.approval("approved"),
            "denied": lambda: self.approval("denied"),
        }
        results: dict[str, str | BaseException] = {}
        for scenario, step in steps.items():
            try:
                results[scenario] = step()
            except Exception as exc:  # recorded as that row's failure
                results[scenario] = exc
        return results


def test_f3_six_framework_samples_report_runs_and_honour_budgets_and_approvals(
    dashboard: Dashboard,
    fake_tg: FakeTelegram,
    run_sample: RunSample,
    start_sample: StartSample,
    rows: Rows,
    record: Record,
) -> None:
    suffix = secrets.token_hex(2)
    cases = [
        Cases(sample, suffix, dashboard, fake_tg, run_sample, start_sample) for sample in SAMPLES
    ]
    with ThreadPoolExecutor(max_workers=len(cases)) as pool:
        results = dict(zip(SAMPLES, pool.map(Cases.all, cases), strict=True))

    for sample in SAMPLES:
        for scenario in SCENARIOS:
            result = results[sample][scenario]
            with rows.row(ID, f"{sample}: {HOW[scenario]}") as c:
                if isinstance(result, BaseException):
                    raise result
                c.evidence = result

    approvals = [
        (sample, scenario, results[sample][scenario])
        for sample in SAMPLES
        for scenario in ("approved", "denied")
    ]
    failed = [f"{s} {d}" for s, d, r in approvals if isinstance(r, BaseException)]
    record(
        "F11",
        "Approve and deny by fake-Telegram tap: the F3 approval checks, six samples each",
        "fail" if failed else "pass",
        f"failed: {', '.join(failed)}" if failed else
        f"{len(approvals)} requests answered by tap: 6 approved (the tool ran), 6 denied "
        "(ToolDenied with the reason, told to the model); see the F3 rows",
    )  # fmt: skip
    rows.assert_all_passed()
