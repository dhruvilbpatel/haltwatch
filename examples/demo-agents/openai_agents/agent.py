"""A support bot on the OpenAI Agents SDK, connected to Haltwatch. Offline by default: a scripted
fake model asks for the tools, so no API key or money is needed. From the repo root:

    uv run --project examples/demo-agents/openai_agents \
        python examples/demo-agents/openai_agents/agent.py --scenario approval

or in its own folder:

    cd examples/demo-agents/openai_agents && uv run python agent.py --scenario approval

Scenarios: run (look up an order, then answer), budget (keep looking up orders until a
budget stops it), approval (email a customer; mark send_email "Needs approval" first). Add
--real to use OpenAI's gpt-4o-mini: put OPENAI_API_KEY in .env and run with
`uv run --env-file .env ...`. Exit codes: 0 finished (also after a denied tool), 2 bad setup,
3 stopped by Haltwatch.
"""

import argparse
import asyncio
import logging
import os
import sys
from typing import Any

from agents import Agent, Runner, function_tool
from fake_model import DemoModel, script

import haltwatch
from haltwatch.adapters.openai_agents import HaltwatchHooks
from haltwatch.transport import Transport

AGENT_NAME = "openai-agents-demo"
SYSTEM = (
    "You are a support bot. Use lookup_order for order questions and send_email to email "
    "customers. When asked to keep checking orders, check order A1, then A2, A3 and so on."
)
PROMPTS = {
    "run": "Where is my order A1?",
    "budget": "Keep checking orders, one after another, until you are stopped.",
    "approval": "Email {to} that their invoice is overdue.",
}
SUMMARIES = {"send_email": lambda to, subject, **_: f"Email to {to}: {subject}"}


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


@function_tool
def lookup_order(order_id: str) -> str:
    """Look up an order's status."""
    return f"Order {order_id} has shipped."


@function_tool
def send_email(to: str, subject: str, body: str) -> str:
    """Send an email to a customer."""
    print(f"sent to {to}", flush=True)  # a real agent would call its mail provider here
    return f"sent to {to}"


def model(args: argparse.Namespace) -> Any:
    if not args.real:
        # Offline there's no OpenAI key, so the SDK's own trace export would warn every run.
        logging.getLogger("openai.agents").setLevel(logging.ERROR)
        steps = script(args.scenario, to=args.to, max_calls=args.max_calls)
        return DemoModel(
            steps, tokens_in=args.tokens_in, tokens_out=args.tokens_out, sleep=args.sleep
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
    chosen = model(args)
    if chosen is None:
        return 2
    haltwatch.init(
        agent=args.agent, api_key=api_key, transport=transport, pause_timeout=args.pause_timeout
    )
    agent = Agent(
        name="support", instructions=SYSTEM, model=chosen, tools=[lookup_order, send_email]
    )
    prompt = PROMPTS[args.scenario].format(to=args.to)
    try:
        result = asyncio.run(
            Runner.run(
                agent,
                prompt,
                hooks=HaltwatchHooks(summaries=SUMMARIES),
                max_turns=args.max_calls + 5,
            )
        )
        print(result.final_output, flush=True)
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
