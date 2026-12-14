"""Manual throughput check for POST /v1/traces (not run in CI).

    uv run python scripts/ingest_load.py --url http://127.0.0.1:8080 --key hwk_... \
        --rate 500 --seconds 60

Sends model spans at a steady rate under a fresh service name, honours 429/503
Retry-After, and prints the service name, spans sent and acknowledged, and p95 latency.
Count what was stored with:
    SELECT count(*) FROM spans s JOIN agents a ON a.id = s.agent_id WHERE a.name = '<service>';
"""

import argparse
import asyncio
import json
import secrets
import statistics
import sys
import time

import httpx


def make_batch(size: int, service: str) -> bytes:
    now = time.time_ns()
    trace_id = secrets.token_hex(16)
    parent = secrets.token_hex(8)
    spans = [
        {
            "traceId": trace_id,
            "spanId": secrets.token_hex(8),
            "parentSpanId": parent,
            "name": "chat gpt-4o-mini",
            "startTimeUnixNano": str(now - 2_000_000_000),
            "endTimeUnixNano": str(now - 1_000_000_000),
            "attributes": [
                {"key": "gen_ai.operation.name", "value": {"stringValue": "chat"}},
                {"key": "gen_ai.provider.name", "value": {"stringValue": "openai"}},
                {"key": "gen_ai.request.model", "value": {"stringValue": "gpt-4o-mini"}},
                {"key": "gen_ai.usage.input_tokens", "value": {"intValue": "120"}},
                {"key": "gen_ai.usage.output_tokens", "value": {"intValue": "30"}},
            ],
        }
        for _ in range(size)
    ]
    resource = {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]}
    payload = {"resourceSpans": [{"resource": resource, "scopeSpans": [{"spans": spans}]}]}
    return json.dumps(payload).encode()


async def run(url: str, key: str, rate: float, seconds: float, batch: int) -> int:
    service = f"load-{secrets.token_hex(3)}"
    latencies: list[float] = []
    totals = {"sent": 0, "acknowledged": 0, "rejected": 0, "retries": 0}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    async with httpx.AsyncClient(base_url=url, headers=headers, timeout=30) as client:

        async def send(body: bytes, size: int) -> None:
            while True:
                started = time.monotonic()
                response = await client.post("/v1/traces", content=body)
                latencies.append(time.monotonic() - started)
                if response.status_code == 200:
                    partial = response.json().get("partialSuccess", {})
                    rejected = int(partial.get("rejectedSpans", 0))
                    totals["rejected"] += rejected
                    totals["acknowledged"] += size - rejected
                    return
                if response.status_code in (429, 503):
                    totals["retries"] += 1
                    await asyncio.sleep(float(response.headers.get("Retry-After", "1")))
                    continue
                raise SystemExit(f"unexpected HTTP {response.status_code}: {response.text}")

        tasks: list[asyncio.Task[None]] = []
        interval = batch / rate
        start = next_at = time.monotonic()
        while time.monotonic() - start < seconds:
            tasks.append(asyncio.create_task(send(make_batch(batch, service), batch)))
            totals["sent"] += batch
            next_at += interval
            await asyncio.sleep(max(0.0, next_at - time.monotonic()))
        await asyncio.gather(*tasks)
        elapsed = time.monotonic() - start

    p95 = statistics.quantiles(latencies, n=20)[-1] * 1000 if len(latencies) > 1 else 0.0
    report = {
        "service": service,
        "spans_sent": totals["sent"],
        "spans_acknowledged": totals["acknowledged"],
        "spans_rejected": totals["rejected"],
        "retries": totals["retries"],
        "seconds": round(elapsed, 1),
        "acknowledged_per_second": round(totals["acknowledged"] / elapsed, 1),
        "p95_ms": round(p95, 1),
    }
    print(json.dumps(report, indent=2))
    return 0 if totals["acknowledged"] == totals["sent"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--key", required=True)
    parser.add_argument("--rate", type=float, default=500.0, help="spans per second")
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--batch", type=int, default=100, help="spans per request")
    args = parser.parse_args()
    return asyncio.run(run(args.url, args.key, args.rate, args.seconds, args.batch))


if __name__ == "__main__":
    sys.exit(main())
