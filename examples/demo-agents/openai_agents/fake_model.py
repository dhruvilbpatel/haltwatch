"""A scripted model for the offline demo: no model is called. Every response reports
gpt-4o-mini usage, so Haltwatch prices it and budgets bite."""

import asyncio
from typing import Any

from agents.testing.model import (
    ModelCall,
    ModelStep,
    ScriptedModel,
    assistant_message,
    function_call,
)
from agents.usage import Usage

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


def _quote(usage: Usage) -> Any:
    def respond(call: ModelCall) -> ModelStep:
        outputs = [
            item
            for item in call.input
            if isinstance(item, dict) and item.get("type") == "function_call_output"
        ]
        said = outputs[-1]["output"] if outputs else "nothing"
        return ModelStep(output=[assistant_message(f"The email tool said: {said}")], usage=usage)

    return respond


class DemoModel(ScriptedModel):
    """A ScriptedModel that names itself gpt-4o-mini and can wait before each answer."""

    def __init__(self, steps: list[Any], *, tokens_in: int, tokens_out: int, sleep: float) -> None:
        usage = Usage(
            requests=1,
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            total_tokens=tokens_in + tokens_out,
        )
        scripted: list[Any] = []
        for index, step in enumerate(steps):
            if isinstance(step, tuple):
                call = function_call(step[0], step[1], call_id=f"call-{index}")
                scripted.append(ModelStep(output=[call], usage=usage))
            elif step == QUOTE:
                scripted.append(ModelStep.respond(_quote(usage)))
            else:
                scripted.append(ModelStep(output=[assistant_message(step)], usage=usage))
        super().__init__(scripted)
        self.model = "gpt-4o-mini"
        self._sleep = sleep

    async def get_response(self, *args: Any, **kwargs: Any) -> Any:
        if self._sleep:
            await asyncio.sleep(self._sleep)
        return await super().get_response(*args, **kwargs)
