"""F11: tools marked risky wait for approve or deny on Telegram; no answer within the time
limit means deny.

Approve and deny by fake-Telegram tap are covered by F3 (six samples each), which also
records an F11 row. Here, expiry: a new agent with a send_email "Needs approval" rule with a
1-minute timeout runs the LangGraph sample's `approval` scenario, and nobody answers. The
agent gets ToolDenied with the expiry reason 60-75 s after the request (measured from the
request's `requested_at` to the sample's answer quoting the denial), the request shows
`expired`, and the fake Telegram message was edited (the same message, its buttons gone).
"""

import secrets

import pytest

from conftest import Dashboard, FakeTelegram, Rows, StartSample, at, buttons, wait_for

pytestmark = pytest.mark.acceptance
ID = "F11"
TIMEOUT_S = 60  # the shortest timeout a rule allows
WINDOW = (60.0, 75.0)
SAID = "The email tool said: "


def test_f11_an_unanswered_approval_expires_as_a_denial(
    dashboard: Dashboard, fake_tg: FakeTelegram, start_sample: StartSample, rows: Rows
) -> None:
    name = f"f11-expiry-{secrets.token_hex(2)}"
    agent_id = dashboard.register(name)
    rule = dashboard.post(
        f"/agents/{agent_id}/tool-rules",
        {"pattern": "send_email", "action": "approve", "timeout_s": TIMEOUT_S},
    )
    live = start_sample("langgraph", "--", "--scenario", "approval", "--agent", name)

    how = (
        f"A send_email rule with a {TIMEOUT_S} s timeout and no answer: the agent gets "
        "ToolDenied with the expiry reason 60–75 s after the request"
    )
    with rows.row(ID, how) as c:
        request = wait_for(lambda: dashboard.approvals(agent_id, "pending"), 120, 0.5, "it")[0]
        before = fake_tg.wait_message(request["id"], 30, lambda m: "Approve" in buttons(m))
        said = live.wait_line(SAID, TIMEOUT_S + 60)
        code = live.wait(60)
        seconds = (said.at - at(request["requested_at"])).total_seconds()
        final = dashboard.get(f"/approvals/{request['id']}")
        approval = final["approval"]
        reason = approval["reason"] or ""
        run = dashboard.runs(agent_id)[0]
        [span] = [
            s for s in dashboard.run(run["id"])["spans"]
            if s["kind"] == "tool" and s["tool_name"] == "send_email"
        ]  # fmt: skip
        attrs = span["attributes"]
        c.evidence = (
            f"{name}: rule {rule['id']} ({rule['timeout_s']} s); request {request['id']} at "
            f"{at(request['requested_at']):%H:%M:%S} UTC; the agent's answer "
            f"{said.text.strip()!r} {seconds:.1f} s later; tool span {span['span_id']} "
            f"{span['status']}, error.type={attrs.get('error.type')}, "
            f"approval.status={attrs.get('haltwatch.approval.status')}; exit {code}"
        )
        assert WINDOW[0] <= seconds <= WINDOW[1], f"{seconds:.1f} s"
        assert reason.startswith("No answer within 1 min"), reason
        assert reason in said.text, "the model wasn't told the expiry reason"
        assert attrs.get("error.type") == "ToolDenied", attrs
        assert attrs.get("haltwatch.approval.status") == "expired", attrs
        assert live.line("sent to ") is None, "the tool ran"
        assert code == 0, f"exit {code}"

    with rows.row(ID, "The request shows `expired`, with the expiry reason") as c:
        c.evidence = (
            f"request {approval['id']}: status {approval['status']}, decided "
            f"{approval['decided_at']} via {approval['decided_via']}, reason {reason!r}"
        )
        assert approval["status"] == "expired", approval["status"]

    with rows.row(ID, "The fake Telegram message was edited: the same message, no buttons") as c:
        after = wait_for(
            lambda: (m := fake_tg.find(request["id"])) is not None and not buttons(m) and m,
            30, 0.5, "the edit",
        )  # fmt: skip
        deliveries = dashboard.get(f"/approvals/{request['id']}")["deliveries"]
        edited = [d for d in deliveries if d["edited_at"]]
        last = after["text"].splitlines()[-2:]
        c.evidence = (
            f"message {before['message_id']}: buttons {sorted(buttons(before))} → none; "
            f"now ends {' / '.join(last)!r}; deliveries edited: "
            f"{[d['edited_at'] for d in edited]}"
        )
        assert after["message_id"] == before["message_id"]
        assert edited, "no delivery of the request has edited_at: the message wasn't edited"
        assert after["text"] != before["text"] and "Expired" in after["text"], after["text"]

    rows.assert_all_passed()
