"""A scripted model for the offline demo: no model is called. Every response reports
gpt-4o-mini usage, so Haltwatch prices it and budgets bite."""

import time
from typing import Any

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage

QUOTE = "<quote the last tool result>"


def script(scenario: str, *, to: str, max_calls: int) -> list[tuple[str, dict[str, str]] | str]:
    """One item per model response: (tool, arguments) asks for a tool; text ends the run."""
    if scenario == "budget":
        calls: list[tuple[str, dict[str, str]] | str] = [
            ("lookup_order", {"order_id": f"A{i}"}) for i in range(1, max_calls + 1)
        ]
        return [*calls, "Done checking orders."]
    if scenario == "approval":
        email = {"to": to, "subject": "Invoice overdue", "body": "Hello, your invoice is overdue."}
        return [("send_email", email), QUOTE]
    return [("lookup_order", {"order_id": "A1"}), "Order A1 has shipped."]


class ScriptedModel(FunctionModel):
    @property
    def system(self) -> str:
        return "openai"  # so Haltwatch picks OpenAI's gpt-4o-mini price


def scripted_model(
    steps: list[Any], *, tokens_in: int, tokens_out: int, sleep: float
) -> ScriptedModel:
    remaining = list(steps)

    def respond(messages: list[Any], info: AgentInfo) -> ModelResponse:
        if sleep:
            time.sleep(sleep)
        step = remaining.pop(0) if remaining else "That's all."
        if isinstance(step, tuple):
            part: TextPart | ToolCallPart = ToolCallPart(step[0], step[1])
        elif step == QUOTE:
            results = [
                str(p.content)
                for m in messages
                for p in getattr(m, "parts", [])
                if isinstance(p, ToolReturnPart)
            ]
            part = TextPart(f"The email tool said: {results[-1] if results else 'nothing'}")
        else:
            part = TextPart(step)
        return ModelResponse(
            parts=[part],
            usage=RequestUsage(input_tokens=tokens_in, output_tokens=tokens_out),
            model_name="gpt-4o-mini",
        )

    return ScriptedModel(respond, model_name="gpt-4o-mini")
