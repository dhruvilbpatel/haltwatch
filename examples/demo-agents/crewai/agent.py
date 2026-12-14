"""A support bot on CrewAI, connected to Haltwatch. Offline by default: a scripted fake model
asks for the tools, so no API key or money is needed. From the repo root:

    uv run --project examples/demo-agents/crewai \
        python examples/demo-agents/crewai/agent.py --scenario approval

or in its own folder:

    cd examples/demo-agents/crewai && uv run python agent.py --scenario approval

Scenarios: run (look up an order, then answer), budget (keep looking up orders until a
budget stops it), approval (email a customer; mark send_email "Needs approval" first). Add
--real to use OpenAI's gpt-4o-mini: put OPENAI_API_KEY in .env and run with
`uv run --env-file .env ...`. Exit codes: 0 finished (also after a denied tool), 2 bad setup,
3 stopped by Haltwatch.
"""

import argparse
import os
import sys
from typing import Any

# CrewAI reads these when it is imported: no telemetry or tracing leaves this process.
os.environ.update(
    CREWAI_DISABLE_TELEMETRY="true", OTEL_SDK_DISABLED="true", CREWAI_TRACING_ENABLED="false"
)

from crewai import Agent, Crew, Task  # noqa: E402
from crewai.tools import tool  # noqa: E402
from fake_model import ScriptedLLM, script  # noqa: E402

import haltwatch  # noqa: E402
from haltwatch.adapters.crewai import install  # noqa: E402
from haltwatch.transport import Transport  # noqa: E402

AGENT_NAME = "crewai-demo"
BACKSTORY = (
    "You are a support bot. Use lookup_order for order questions and send_email to email "
    "customers. When asked to keep checking orders, check order A1, then A2, A3 and so on."
)
PROMPTS = {
    "run": "Where is my order A1?",
    "budget": "Keep checking orders, one after another, until you are stopped.",
    "approval": "Email {to} that their invoice is overdue.",
}
SUMMARIES = {"send_email": lambda to, subject, **_: f"Email to {to}: {subject}"}


@tool("lookup_order")
def lookup_order(order_id: str) -> str:
    """Look up an order's status."""
    return f"Order {order_id} has shipped."


@tool("send_email")
def send_email(to: str, subject: str, body: str) -> str:
    """Send an email to a customer."""
    print(f"sent to {to}", flush=True)  # a real agent would call its mail provider here
    return f"sent to {to}"


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--scenario", choices=sorted(PROMPTS), default="run")
    parser.add_argument("--real", action="store_true", help="use OpenAI's gpt-4o-mini")
    parser.add_argument("--agent", default=AGENT_NAME)
    parser.add_argument("--to", default="client@acme.com")
    parser.add_argument("--max-calls", type=int, default=40)
    parser.add_argument("--tokens-in", type=int, default=20_000)
    parser.add_argument("--tokens-out", type=int, default=500)
    parser.add_argument("--sleep", type=float, default=0.0)
    parser.add_argument("--pause-timeout", type=float, default=120.0)
    return parser.parse_args(argv)


def chat_model(args: argparse.Namespace) -> Any:
    if not args.real:
        steps = script(args.scenario, to=args.to, max_calls=args.max_calls)
        return ScriptedLLM(
            model="gpt-4o-mini",
            steps=steps,
            tokens_in=args.tokens_in,
            tokens_out=args.tokens_out,
            sleep=args.sleep,
        )
    if not os.environ.get("OPENAI_API_KEY"):
        print(
            "Set OPENAI_API_KEY in .env and run with `uv run --env-file .env ...` to use --real",
            file=sys.stderr,
        )
        return None
    return "gpt-4o-mini"


def main(
    argv: list[str] | None = None,
    *,
    transport: Transport | None = None,
    api_key: str | None = None,
) -> int:
    args = parse(argv)
    model = chat_model(args)
    if model is None:
        return 2
    haltwatch.init(
        agent=args.agent, api_key=api_key, transport=transport, pause_timeout=args.pause_timeout
    )
    install(summaries=SUMMARIES)
    support = Agent(
        role="support",
        goal="Answer the customer",
        backstory=BACKSTORY,
        llm=model,
        tools=[lookup_order, send_email],
        allow_delegation=False,
        max_iter=args.max_calls + 5,
    )
    task = Task(
        description=PROMPTS[args.scenario].format(to=args.to),
        expected_output="A short answer for the customer.",
        agent=support,
    )
    try:
        output = Crew(agents=[support], tasks=[task]).kickoff()
        print(output.raw, flush=True)
        return 0
    except Exception as error:
        stop = haltwatch.stopped_by(error)
        if stop is None:
            raise
        print(f"stopped: {stop}", flush=True)
        return 3
    finally:
        haltwatch.flush()
        haltwatch.shutdown()


if __name__ == "__main__":
    sys.exit(main())
