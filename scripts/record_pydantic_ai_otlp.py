"""Record the OTLP/JSON fixture for the F4 test: a real Pydantic AI run with its built-in
OpenTelemetry and no Haltwatch SDK.

    uv run --no-project --with pydantic-ai-slim==2.55.0 --with opentelemetry-sdk==1.45.1 \
        --with opentelemetry-exporter-otlp-proto-common==1.45.1 \
        python scripts/record_pydantic_ai_otlp.py > apps/server/tests/fixtures/otlp/pydantic_ai.json

The model name is rewritten to gpt-4o-mini (provider openai) so the test can price it.
"""

import base64
import json
import os
import sys

os.environ["PYDANTIC_AI_NO_BANNER"] = "1"

from google.protobuf.json_format import MessageToDict
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel

REWRITE = {
    "gen_ai.provider.name": "openai",
    "gen_ai.system": "openai",
    "gen_ai.request.model": "gpt-4o-mini",
    "gen_ai.response.model": "gpt-4o-mini",
    "model_name": "gpt-4o-mini",
}


def main() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource.create({"service.name": "pydantic-ai-otel"}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    Agent.instrument_all()
    agent = Agent(TestModel(), name="pydantic-ai-otel")

    @agent.tool_plain
    def lookup_order(order_id: str) -> str:
        return "shipped"

    agent.run_sync("Where is my order?")
    # OTLP/JSON wants hex IDs and integer enums, unlike protobuf's default JSON mapping.
    payload = MessageToDict(
        encode_spans(exporter.get_finished_spans()), use_integers_for_enums=True
    )
    for resource in payload["resourceSpans"]:
        for scope in resource["scopeSpans"]:
            for span in scope["spans"]:
                for key in ("traceId", "spanId", "parentSpanId"):
                    if key in span:
                        span[key] = base64.b64decode(span[key]).hex()
                for attribute in span.get("attributes", []):
                    if attribute["key"] in REWRITE and "stringValue" in attribute["value"]:
                        attribute["value"] = {"stringValue": REWRITE[attribute["key"]]}
                span["name"] = span["name"].replace("chat test", "chat gpt-4o-mini")
    json.dump(payload, sys.stdout, indent=1)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
