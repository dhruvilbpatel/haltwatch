"""A scripted chat model for the offline demo: no model is called. Every response reports
gpt-4o-mini usage, so Haltwatch prices it and budgets bite."""

import time
import uuid
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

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


class ScriptedChat(BaseChatModel):
    steps: list[Any]
    tokens_in: int = 20_000
    tokens_out: int = 500
    sleep: float = 0.0

    @property
    def _llm_type(self) -> str:
        return "haltwatch-demo-fake"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ScriptedChat":
        return self

    def _get_ls_params(self, stop: list[str] | None = None, **kwargs: Any) -> Any:
        return {"ls_provider": "openai", "ls_model_name": "gpt-4o-mini", "ls_model_type": "chat"}

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self.sleep:
            time.sleep(self.sleep)
        step = self.steps.pop(0) if self.steps else "That's all."
        usage = {
            "input_tokens": self.tokens_in,
            "output_tokens": self.tokens_out,
            "total_tokens": self.tokens_in + self.tokens_out,
        }
        meta = {"model_name": "gpt-4o-mini"}
        if isinstance(step, tuple):
            call = {"name": step[0], "args": step[1], "id": f"call-{uuid.uuid4().hex[:8]}"}
            message = AIMessage(
                content="", tool_calls=[call], usage_metadata=usage, response_metadata=meta
            )
        else:
            if step == QUOTE:
                results = [m.content for m in messages if isinstance(m, ToolMessage)]
                step = f"The email tool said: {results[-1] if results else 'nothing'}"
            message = AIMessage(content=step, usage_metadata=usage, response_metadata=meta)
        return ChatResult(generations=[ChatGeneration(message=message)])
