"""A plain-Python agent connected to Haltwatch, using a fake model so it costs nothing.

Run it against a Haltwatch server:

    HALTWATCH_URL=http://127.0.0.1:8080 HALTWATCH_API_KEY=hwk_... \
        uv run python examples/demo-agents/plain_python/agent.py
"""

from types import SimpleNamespace

import haltwatch
from haltwatch.transport import Transport

AGENT_NAME = "plain-python-demo"
MODEL = "gpt-4o-mini"


class FakeModel:
    """Answers the way the OpenAI client does: an object with `model` and `usage`."""

    def complete(self, prompt: str) -> SimpleNamespace:
        usage = SimpleNamespace(
            prompt_tokens=120,
            completion_tokens=30,
            prompt_tokens_details=SimpleNamespace(cached_tokens=0),
        )
        return SimpleNamespace(model=MODEL, usage=usage, text=f"Done: {prompt}")


@haltwatch.tool
def lookup_invoice(invoice_id: str) -> dict[str, str]:
    return {"id": invoice_id, "status": "unpaid"}


def handle(model: FakeModel, invoice_id: str) -> str:
    with haltwatch.run(trigger="demo"):
        with haltwatch.model_call(provider="openai", model=MODEL) as call:
            call.record(model.complete(f"plan a follow-up for {invoice_id}"))
        invoice = lookup_invoice(invoice_id)
        with haltwatch.model_call(provider="openai", model=MODEL) as call:
            response = model.complete(f"write a reminder for {invoice['id']}")
            call.record(response)
        return str(response.text)


def main(transport: Transport | None = None, api_key: str | None = None) -> None:
    haltwatch.init(agent=AGENT_NAME, api_key=api_key, transport=transport)
    model = FakeModel()
    for invoice_id in ("INV-1001", "INV-1002"):
        print(handle(model, invoice_id))
    haltwatch.flush()


if __name__ == "__main__":
    main()
