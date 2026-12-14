"""The demo agents and their settings."""

from dataclasses import dataclass


@dataclass(frozen=True)
class DemoAgent:
    name: str
    lifecycle: str = "short_lived"
    dead_after_s: int | None = None
    stuck_after_min: int | None = None
    schedule: str | None = None
    schedule_grace_min: int = 5
    loop_threshold: int | None = None
    # (pattern, action, timeout_s)
    rules: tuple[tuple[str, str, int], ...] = ()
    # (period, limit, action_on_exceed)
    budgets: tuple[tuple[str, str, str], ...] = ()


DEMO_AGENTS: tuple[DemoAgent, ...] = (
    DemoAgent("support-langgraph"),
    DemoAgent("support-pydantic"),
    DemoAgent("support-claude"),
    DemoAgent("mailer-openai", rules=(("send_email", "approve", 120),)),
    # Google ADK's fake reports 20,000 in + 500 out tokens of gemini-2.5-flash per call:
    # $0.00725, about 0.64 INR at the bundled 88.712 INR/USD. 2.50 lets 4 calls through and
    # refuses the 5th (3 calls are 1.93, 4 are 2.57).
    DemoAgent("budget-adk", budgets=(("run", "2.50", "stop_run"),)),
    DemoAgent("looper"),
    DemoAgent("heartbeat-dead", lifecycle="always_on", dead_after_s=60),
    DemoAgent("stuck", stuck_after_min=2),
    DemoAgent(
        "nightly-report", lifecycle="scheduled", schedule="*/10 * * * *", schedule_grace_min=1
    ),
    # spender.py reports 1,000 in + 500 out tokens of gpt-4o-mini per call: $0.00045, about
    # 0.040 INR. 0.80 is 20 calls, about 10 s at --sleep 0.5.
    DemoAgent("runaway", budgets=(("day", "0.80", "pause"),)),
    DemoAgent("support-crewai"),
)
