"""An agent that sends one (fake) email per run, for the approvals demo and end-to-end tests.

    HALTWATCH_URL=http://127.0.0.1:8080 HALTWATCH_API_KEY=hwk_... \
        uv run python examples/demo-agents/plain_python/mailer.py --to client@acme.com

Add a rule "send_email → Needs approval" on the agent's page first: each run then waits until
an owner approves or denies the email on Telegram or in the dashboard. Nothing is sent: the
tool prints instead. Exit code 0 when the email went out, 4 when it was denied, 3 when
Haltwatch stopped the agent another way.
"""

import argparse
import sys

import haltwatch

AGENT_NAME = "mailer-demo"


@haltwatch.tool(summary=lambda to, subject, **_: f"Email to {to}: {subject}")
def send_email(to: str, subject: str, body: str, api_key: str = "sk-demo-not-a-real-key") -> str:
    print(f"sent to {to}", flush=True)  # a real agent would call its mail provider here
    return "ok"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent", default=AGENT_NAME)
    parser.add_argument("--to", default="client@acme.com")
    parser.add_argument("--subject", default="Invoice overdue")
    args = parser.parse_args(argv)
    haltwatch.init(agent=args.agent)
    try:
        with haltwatch.run(trigger="mailer"):
            send_email(args.to, args.subject, "Hello, your invoice is overdue.")
        return 0
    except haltwatch.ToolDenied as exc:
        print(f"denied: {exc}", flush=True)
        return 4
    except haltwatch.HaltwatchStop as exc:
        print(f"stopped: {exc}", flush=True)
        return 3
    finally:
        haltwatch.flush()
        haltwatch.shutdown()


if __name__ == "__main__":
    sys.exit(main())
