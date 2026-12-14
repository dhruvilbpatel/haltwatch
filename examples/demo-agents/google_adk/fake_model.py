"""A scripted Gemini model for the offline demo: no model is called. Every response reports
gemini-2.5-flash usage, so Haltwatch prices it and budgets bite."""

import asyncio
from collections.abc import AsyncGenerator
from typing import Any

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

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


def last_tool_result(request: LlmRequest) -> str:
    """The text of the newest tool result in the conversation."""
    for content in reversed(request.contents):
        for part in content.parts or []:
            response = part.function_response
            if response is not None:
                data: Any = response.response or {}
                return str(data.get("result", data.get("error", data)))
    return "nothing"


class ScriptedGemini(BaseLlm):
    model: str = "gemini-2.5-flash"
    steps: list[Any]
    tokens_in: int = 20_000
    tokens_out: int = 500
    sleep: float = 0.0

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        if self.sleep:
            await asyncio.sleep(self.sleep)
        step = self.steps.pop(0) if self.steps else "That's all."
        if isinstance(step, tuple):
            call = types.FunctionCall(name=step[0], args=dict(step[1]))
            parts = [types.Part(function_call=call)]
        else:
            if step == QUOTE:
                step = f"The email tool said: {last_tool_result(llm_request)}"
            parts = [types.Part(text=step)]
        yield LlmResponse(
            content=types.Content(role="model", parts=parts),
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=self.tokens_in,
                candidates_token_count=self.tokens_out,
                total_token_count=self.tokens_in + self.tokens_out,
            ),
            model_version="gemini-2.5-flash",
        )
