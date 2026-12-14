"""A support bot on the Claude Agent SDK, connected to Haltwatch. Offline by default: a scripted
fake CLI asks for the tools, so no API key or money is needed. From the repo root:

    uv run --project examples/demo-agents/claude_agent \
        python examples/demo-agents/claude_agent/agent.py --scenario approval

or in its own folder:

    cd examples/demo-agents/claude_agent && uv run python agent.py --scenario approval

Scenarios: run (look up an order, then answer), budget (keep looking up orders until a
budget stops it), approval (email a customer; mark mcp__support__send_email "Needs approval"
first: the SDK names an in-process MCP tool mcp__<server>__<tool>). Add --real to use Claude
Haiku (claude-haiku-5-5): put ANTHROPIC_API_KEY in .env and run with
`uv run --env-file .env ...`. Exit codes: 0 finished (also after a denied tool), 2 bad setup,
3 stopped by Haltwatch.
"""

import argparse
import asyncio
import os
import sys
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    TextBlock,
    create_sdk_mcp_server,
    tool,
)
from fake_model import ScriptedCLI, script

import haltwatch
from haltwatch.adapters.claude_agent import query
from haltwatch.transport import Transport

AGENT_NAME = "claude-agent-demo"
MODEL = "claude-haiku-5-5"
SYSTEM = (
    "You are a support bot. Use lookup_order for order questions and send_email to email "
    "customers. When asked to keep checking orders, check order A1, then A2, A3 and so on."
)
PROMPTS = {
    "run": "Where is my order A1?",
    "budget": "Keep checking orders, one after another, until you are stopped.",
    "approval": "Email {to} that their invoice is overdue.",
}
TOOLS = ["mcp__support__lookup_order", "mcp__support__send_email"]
SUMMARIES = {"mcp__support__send_email": lambda to, subject, **_: f"Email to {to}: {subject}"}


@tool("lookup_order", "Look up an order's status.", {"order_id": str})
async def lookup_order(args: dict[str, Any]) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": f"Order {args['order_id']} has shipped."}]}


@tool("send_email", "Send an email to a customer.", {"to": str, "subject": str, "body": str})
async def send_email(args: dict[str, Any]) -> dict[str, Any]:
    print(f"sent to {args['to']}", flush=True)  # a real agent would call its mail provider here
    return {"content": [{"type": "text", "text": f"sent to {args['to']}"}]}


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--scenario", choices=sorted(PROMPTS), default="run")
    parser.add_argument("--real", action="store_true", help=f"use Claude Haiku ({MODEL})")
    parser.add_argument("--agent", default=AGENT_NAME)
    parser.add_argument("--to", default="client@acme.com")
    parser.add_argument("--max-calls", type=int, default=40)
    parser.add_argument("--tokens-in", type=int, default=20_000)
    parser.add_argument("--tokens-out", type=int, default=500)
    parser.add_argument("--sleep", type=float, default=0.0)
    parser.add_argument("--pause-timeout", type=float, default=120.0)
    return parser.parse_args(argv)


def fake_cli(args: argparse.Namespace) -> ScriptedCLI | None:
    """The fake CLI offline; None for --real, where the SDK starts its bundled CLI. The SDK's
    own max_budget_usd backstop is a CLI flag set when the SDK spawns the CLI, so it applies to
    --real only: offline, with a custom transport, Haltwatch checks between turns (when the
    prompt is sent and before each tool call)."""
    if args.real:
        return None
    steps = script(args.scenario, to=args.to, max_calls=args.max_calls)
    return ScriptedCLI(
        steps, tokens_in=args.tokens_in, tokens_out=args.tokens_out, sleep=args.sleep
    )


async def ask(prompt: str, options: ClaudeAgentOptions, fake: ScriptedCLI | None) -> str:
    answer = ""
    async for message in query(prompt=prompt, options=options, transport=fake, summaries=SUMMARIES):
        if isinstance(message, AssistantMessage):
            text = "".join(b.text for b in message.content if isinstance(b, TextBlock))
            answer = text or answer
        elif isinstance(message, ResultMessage) and message.result:
            answer = message.result
    return answer


def main(
    argv: list[str] | None = None,
    *,
    transport: Transport | None = None,
    api_key: str | None = None,
) -> int:
    args = parse(argv)
    if args.real and not os.environ.get("ANTHROPIC_API_KEY"):
        print(
            "Set ANTHROPIC_API_KEY in .env and run with `uv run --env-file .env ...` to use --real",
            file=sys.stderr,
        )
        return 2
    haltwatch.init(
        agent=args.agent, api_key=api_key, transport=transport, pause_timeout=args.pause_timeout
    )
    support = create_sdk_mcp_server(name="support", tools=[lookup_order, send_email])
    options = ClaudeAgentOptions(
        model=MODEL,
        system_prompt=SYSTEM,
        mcp_servers={"support": support},
        # Only these two run unasked; any other tool needs a permission answer, and nothing here
        # gives one, so --real can't run Bash or edit files.
        allowed_tools=TOOLS,
        permission_mode="default",
    )
    prompt = PROMPTS[args.scenario].format(to=args.to)
    try:
        print(asyncio.run(ask(prompt, options, fake_cli(args))), flush=True)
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
