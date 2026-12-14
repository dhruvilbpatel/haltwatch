"""F10: pause and kill from the dashboard or Telegram; the agent obeys at its next model or
tool call, within 10 seconds.

Running agents: the LangGraph sample (the support-langgraph sample) in its `budget` scenario
with `--sleep 1`, so it calls the model about once a second until it is stopped. Each case is
its own new agent, so the demo's agents are left alone:
- pause from the dashboard API, then resume there;
- pause from a fake-Telegram tap (the Pause button of the incident its day "alert" budget
  raises), then resume by a tap;
- kill from the dashboard API, then resume there;
- kill from a fake-Telegram tap (Kill, then Confirm kill, on the incident of a day budget
  that paused it; the agent is holding its next call).
The time is from just before the command (the POST, or the tap) to the sample's "stopped:"
line, which it prints when the refused call raises; at most 10 s. With `--pause-timeout 0` a
paused call raises at once instead of holding, so the refusal shows in the output.

An idle agent (registered, no process): pause, then kill, from the dashboard API; each time
its next run is refused at its first call, and after a resume the next run goes.

The cases run side by side; the rows are recorded afterwards in a fixed order.
"""

import secrets
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest

from conftest import (
    Dashboard,
    FakeTelegram,
    LiveSample,
    Rows,
    RunSample,
    StartSample,
    at,
    buttons,
    wait_for,
)

pytestmark = pytest.mark.acceptance
ID = "F10"
WITHIN_S = 10.0
SAMPLE = "langgraph"
BUSY = ("--scenario", "budget", "--max-calls", "300", "--sleep", "1")
ALERT_BUDGET = "0.50"  # INR: crossed at the 2nd call (about 0.29 INR each), and only alerts
PAUSE_BUDGET = "0.50"
Steps = dict[str, str]  # step → evidence, filled in as each step passes


class Control:
    def __init__(
        self,
        suffix: str,
        dash: Dashboard,
        tg: FakeTelegram,
        run_sample: RunSample,
        start_sample: StartSample,
    ) -> None:
        self.suffix, self.dash, self.tg = suffix, dash, tg
        self.run_sample, self.start_sample = run_sample, start_sample

    def busy(self, case: str, *, pause_timeout: str = "0") -> tuple[str, str, LiveSample]:
        """A new agent with a long run going: its name, ID and process, once the run has
        made two model calls."""
        name = f"f10-{case}-{self.suffix}"
        agent_id = self.dash.register(name)
        return name, agent_id, self.going(name, agent_id, pause_timeout)

    def going(self, name: str, agent_id: str, pause_timeout: str = "0") -> LiveSample:
        live = self.start_sample(
            SAMPLE, "--", *BUSY, "--agent", name, "--pause-timeout", pause_timeout
        )

        def calling() -> bool:
            runs = self.dash.runs(agent_id)
            return bool(runs) and runs[0]["status"] == "running" and runs[0]["model_calls"] >= 2

        wait_for(calling, 120, 0.5, f"{name}'s run")
        return live

    def refused(self, live: LiveSample, since: datetime, word: str) -> tuple[float, str]:
        """Seconds from `since` to the sample's "stopped:" line; the line. The sample must
        then exit 3 and the line must name the stop (`word`, e.g. "Paused")."""
        line = live.wait_line("stopped:", 30)
        code = live.wait(60)
        seconds = (line.at - since).total_seconds()
        assert code == 3, f"exit {code}: {live.output()}"
        assert word in line.text, f"stop line {line.text!r}"
        return seconds, line.text.strip()

    def next_run_goes(self, name: str, agent_id: str) -> str:
        done = self.run_sample(SAMPLE, "--", "--scenario", "run", "--agent", name, timeout=240)
        assert done.returncode == 0, f"after the resume: exit {done.returncode}"
        run = self.dash.runs(agent_id)[0]
        assert run["status"] == "succeeded", f"run {run['id']} is {run['status']}"
        return f"after the resume the next run {run['id']} succeeded (exit 0)"

    def status(self, agent_id: str) -> str:
        agent = self.dash.agent_by_id(agent_id)
        return f"{agent['status']} (cause {agent['status_cause']})"

    # --- the cases ------------------------------------------------------------------------

    def dashboard_pause(self, out: Steps) -> None:
        name, agent_id, live = self.busy("dash-pause")
        since = datetime.now(UTC)
        self.dash.command(agent_id, "pause")
        seconds, line = self.refused(live, since, "Paused")
        evidence = f"{name}: paused from the dashboard; {seconds:.2f} s to {line!r}"
        assert seconds <= WITHIN_S, evidence
        out["pause"] = f"{evidence}; exit 3"
        self.dash.command(agent_id, "resume")
        out["pause-resume"] = self.next_run_goes(name, agent_id)

    def telegram_pause(self, out: Steps) -> None:
        name = f"f10-tg-pause-{self.suffix}"
        agent_id = self.dash.register(name)
        self.dash.post(
            "/budgets",
            {"agent_id": agent_id, "period": "day", "limit": ALERT_BUDGET,
             "action_on_exceed": "alert"},
        )  # fmt: skip
        live = self.going(name, agent_id)
        incident = wait_for(
            lambda: self.dash.incidents(agent_id, "budget_exceeded"), 60, 0.5, "the alert"
        )[0]
        message = self.tg.wait_message(incident["id"], 30, lambda m: "Pause" in buttons(m))
        since = datetime.now(UTC)
        self.tg.tap(buttons(message)["Pause"])
        seconds, line = self.refused(live, since, "Paused")
        evidence = (
            f"{name}: tapped Pause on Telegram message {message['message_id']} (incident "
            f"{incident['id']}, {incident['summary']!r}); {seconds:.2f} s to {line!r}"
        )
        assert seconds <= WITHIN_S, evidence
        assert self.dash.agent_by_id(agent_id)["status"] == "paused"
        out["pause"] = f"{evidence}; exit 3"
        self.tg.tap_label(incident["id"], "Resume")
        wait_for(lambda: self.dash.agent_by_id(agent_id)["status"] == "active", 30, 0.5, "resume")
        out["pause-resume"] = f"resumed by a Resume tap; {self.next_run_goes(name, agent_id)}"

    def dashboard_kill(self, out: Steps) -> None:
        name, agent_id, live = self.busy("dash-kill")
        since = datetime.now(UTC)
        self.dash.command(agent_id, "kill")
        seconds, line = self.refused(live, since, "Killed")
        evidence = f"{name}: killed from the dashboard; {seconds:.2f} s to {line!r}"
        assert seconds <= WITHIN_S, evidence
        out["kill"] = f"{evidence}; exit 3; agent {self.status(agent_id)}"
        self.dash.command(agent_id, "resume")
        out["kill-resume"] = self.next_run_goes(name, agent_id)

    def telegram_kill(self, out: Steps) -> None:
        name = f"f10-tg-kill-{self.suffix}"
        agent_id = self.dash.register(name)
        self.dash.post(
            "/budgets",
            {"agent_id": agent_id, "period": "day", "limit": PAUSE_BUDGET,
             "action_on_exceed": "pause"},
        )  # fmt: skip
        live = self.going(name, agent_id, pause_timeout="120")  # it holds once paused
        incident = wait_for(
            lambda: self.dash.incidents(agent_id, "budget_exceeded"), 60, 0.5, "the stop"
        )[0]
        self.tg.tap_label(incident["id"], "Kill")
        message = self.tg.wait_message(incident["id"], 30, lambda m: "Confirm kill" in buttons(m))
        since = datetime.now(UTC)
        self.tg.tap(buttons(message)["Confirm kill"])
        seconds, line = self.refused(live, since, "Killed")
        evidence = (
            f"{name}: paused by its day budget and holding its next call; tapped Kill, then "
            f"Confirm kill on Telegram message {message['message_id']}; {seconds:.2f} s from "
            f"the confirm to {line!r}; exit 3; agent {self.status(agent_id)}"
        )
        assert seconds <= WITHIN_S, evidence
        out["kill"] = evidence

    def idle(self, out: Steps) -> None:
        name = f"f10-idle-{self.suffix}"
        agent_id = self.dash.register(name)
        for command, word in (("pause", "Paused"), ("kill", "Killed")):
            self.dash.command(agent_id, command)
            started = datetime.now(UTC)
            live = self.start_sample(SAMPLE, "--", "--scenario", "run", "--agent", name,
                                     "--pause-timeout", "0")  # fmt: skip
            seconds, line = self.refused(live, started, word)
            runs = self.dash.runs(agent_id)
            # The refused call's span is still recorded (error, no tokens): count tokens
            mine = [r for r in runs if at(r["started_at"]) >= started]
            tokens = sum(r["tokens_in"] + r["tokens_out"] for r in mine)
            assert tokens == 0, f"{tokens} tokens: a model call went through"
            refused = (
                f"{name} (idle): {command} from the dashboard; its next run was refused at its "
                f"first call ({line!r}, exit 3, 0 tokens: no call reached the model), "
                f"{seconds:.1f} s after the process started"
            )
            self.dash.command(agent_id, "resume")
            out[command] = f"{refused}; {self.next_run_goes(name, agent_id)}"


HOW = {
    ("dashboard_pause", "pause"): "Running agent: pause from the dashboard API; from the command "
    "to the refused call ≤ 10 s",
    ("dashboard_pause", "pause-resume"): "Running agent: a resume from the dashboard API lets "
    "the next run go",
    ("telegram_pause", "pause"): "Running agent: pause from a fake-Telegram tap (Pause on its "
    "budget alert); from the tap to the refused call ≤ 10 s",
    ("telegram_pause", "pause-resume"): "Running agent: a Resume tap lets the next run go",
    ("dashboard_kill", "kill"): "Running agent: kill from the dashboard API; from the command "
    "to the refused call ≤ 10 s",
    ("dashboard_kill", "kill-resume"): "Killed agent: a resume from the dashboard API lets the "
    "next run go",
    ("telegram_kill", "kill"): "Running agent: kill from fake-Telegram taps (Kill, Confirm "
    "kill); from the confirm to the refused call ≤ 10 s",
    ("idle", "pause"): "Idle agent: pause from the dashboard API refuses its next run at the "
    "first call; a resume lets the next run go",
    ("idle", "kill"): "Idle agent: kill from the dashboard API refuses its next run at the "
    "first call; a resume lets the next run go",
}


def test_f10_pause_and_kill_from_the_dashboard_and_telegram_within_10_seconds(
    dashboard: Dashboard,
    fake_tg: FakeTelegram,
    run_sample: RunSample,
    start_sample: StartSample,
    rows: Rows,
) -> None:
    control = Control(secrets.token_hex(2), dashboard, fake_tg, run_sample, start_sample)
    cases: dict[str, Callable[[Steps], None]] = {
        "dashboard_pause": control.dashboard_pause,
        "telegram_pause": control.telegram_pause,
        "dashboard_kill": control.dashboard_kill,
        "telegram_kill": control.telegram_kill,
        "idle": control.idle,
    }
    steps: dict[str, Steps] = {name: {} for name in cases}
    errors: dict[str, BaseException] = {}

    def attempt(name: str) -> None:
        try:
            cases[name](steps[name])
        except Exception as exc:  # the step it stopped at fails with it; later ones too
            errors[name] = exc

    with ThreadPoolExecutor(max_workers=len(cases)) as pool:
        list(pool.map(attempt, cases))
    for (case, step), how in HOW.items():
        with rows.row(ID, how) as c:
            if step not in steps[case]:
                raise errors.get(case) or AssertionError("not reached")
            c.evidence = steps[case][step]
    rows.assert_all_passed()
