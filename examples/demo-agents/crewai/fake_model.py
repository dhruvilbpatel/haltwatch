"""A scripted model for the offline demo: no model is called. It answers in the ReAct text form
CrewAI parses, and reports gpt-4o-mini usage, so Haltwatch prices it and budgets bite."""

import json
import time
from typing import Any

from crewai.llms.base_llm import BaseLLM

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


def last_observation(messages: Any) -> str:
    """The newest tool result CrewAI put back into the conversation."""
    for message in reversed(messages if isinstance(messages, list) else []):
        content = str(message.get("content") or "")
        if message.get("role") == "assistant" and "\nObservation: " in content:
            return content.split("\nObservation: ", 1)[1].strip()
    return "nothing"


class ScriptedLLM(BaseLLM):
    model: str = "gpt-4o-mini"
    steps: Any = None
    tokens_in: int = 20_000
    tokens_out: int = 500
    sleep: float = 0.0

    def call(
        self,
        messages: Any,
        tools: Any = None,
        callbacks: Any = None,
        available_functions: Any = None,
        from_task: Any = None,
        from_agent: Any = None,
        response_model: Any = None,
    ) -> str:
        if self.sleep:
            time.sleep(self.sleep)
        self._track_token_usage_internal(
            {
                "prompt_tokens": self.tokens_in,
                "completion_tokens": self.tokens_out,
                "total_tokens": self.tokens_in + self.tokens_out,
            }
        )
        step = self.steps.pop(0) if self.steps else "That's all."
        if isinstance(step, tuple):
            return f"Thought: I need {step[0]}\nAction: {step[0]}\nAction Input: " + json.dumps(
                step[1]
            )
        if step == QUOTE:
            step = f"The email tool said: {last_observation(messages)}"
        return f"Thought: done\nFinal Answer: {step}"

    def supports_function_calling(self) -> bool:
        return False
