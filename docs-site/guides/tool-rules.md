# Tool rules and approvals

Give each SDK agent tool rules on its page under **Tool rules**:

| Rule | What happens |
| --- | --- |
| **Allow** | The tool runs |
| **Deny** | The tool doesn't run; the agent gets `ToolDenied` (or, in a framework, the model gets the reason) |
| **Needs approval** | The call waits until a workspace owner approves or denies it on Telegram or the dashboard's **Approvals** page. No answer within the rule's timeout (1–60 minutes, default 10) means deny |

A rule matches a tool name or a pattern such as `send_*`. The most specific rule wins (an
exact name, then the pattern with the most letters); tools no rule matches run as before.
Rule changes reach a running agent within about 5 seconds.

![An approval waiting for an answer](../assets/images/approval.png)

## Try it

1. Give any tool a rule on your agent's page.
2. Run the agent.
3. Approve or deny the waiting call from Telegram or the **Approvals** page. Approve and the
   tool runs; deny and the agent gets the reason.

## In your code

```python
@haltwatch.tool(summary=lambda to, subject, **_: f"Email to {to}: {subject}")
def send_email(to: str, subject: str, body: str) -> str: ...


@haltwatch.tool(summary=False)  # the approver sees no arguments at all
def rotate_keys(vault: str) -> None: ...


try:
    send_email("client@acme.com", "Invoice overdue", body)
except haltwatch.ToolDenied as exc:  # a deny rule, a denial or no answer in time
    log.info("not sent: %s", exc)
```

`ToolDenied` subclasses `HaltwatchStop`, so catch it first if you catch both. A denial refuses
only that call: the agent isn't paused or killed, and if you catch it inside the run, the run
carries on. If Haltwatch can't be reached while a call needs approval, the call is denied.

Framework adapters take the same summaries as a dict:
`summaries={"send_email": lambda to, subject, **_: f"Email to {to}: {subject}", "charge_card": False}`.

## Duplicate calls and restarts

Two identical calls (same agent, tool and arguments) waiting at the same moment share one
approval, and an agent restarted while it waits picks up the same request instead of asking
twice.

## Privacy

By default the approver sees a **redacted preview** of the arguments, built by the SDK:

- values of secret-looking keys (`password`, `token`, `api_key`, …) are masked at any depth;
- values are capped (about 1 KB in all).

`summary=` replaces the preview with your own text; `summary=False` sends none. The stored
preview is wiped 30 days after the decision.

## When Haltwatch is down as the agent starts

The SDK learns an agent's rules from Haltwatch. If Haltwatch can't be reached when an agent
starts, its tools run unchecked until the rules load, **unless** you tell the agent it is
fail-closed:

```python
haltwatch.init(agent="payments-bot", failure_mode="fail_closed")
# or: HALTWATCH_FAILURE_MODE=fail_closed
```

Then it refuses tool calls with `HaltwatchUnavailable` until the rules load. See
[Failure modes](failure-modes.md).
