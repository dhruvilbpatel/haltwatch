"""Measure lease latency: N lease requests, C at a time, against a running Haltwatch.

    uv run python scripts/lease_load.py --url http://127.0.0.1:8080 --key hwk_... \
        --requests 2000 --concurrency 10 --agents 1

Create a daily budget for the workspace first, so leases go through the reservation path.
Each granted lease is released straight away (untimed), so the run measures steady-state
grants rather than a budget filling up. Latency percentiles cover grants only. `--agents N`
spreads the requests over N agents (request k uses agent k % N); one agent at concurrency 10
measures how that agent's lock serialises its runs. A 429 means the control rate limit was
hit: raise HALTWATCH_CONTROL_RATE for the run, or the numbers measure the limiter.
"""

import argparse
import asyncio
import math
import secrets
import statistics
import time
from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class ShapeResult:
    granted: int
    denied: int
    errors: int
    rate_limited: int
    release_failures: int
    p50_ms: float | None
    p95_ms: float | None
    denied_p50_ms: float | None = None


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[math.ceil(len(ordered) * 0.95) - 1]


async def run_shape(
    url: str, key: str, requests: int, concurrency: int, agents: int = 1
) -> ShapeResult:
    headers = {"Authorization": f"Bearer {key}"}
    async with httpx.AsyncClient(base_url=url, headers=headers, timeout=10) as client:
        agent_ids: list[str] = []
        for n in range(1, agents + 1):
            reply = await client.post("/v1/agents", json={"name": f"lease-load-{n}"})
            reply.raise_for_status()
            agent_ids.append(reply.json()["agent_id"])
        grants: list[float] = []
        denials: list[float] = []
        errors = 0
        rate_limited = 0
        release_failures = 0
        queue: asyncio.Queue[int] = asyncio.Queue()
        for n in range(requests):
            queue.put_nowait(n)

        async def worker() -> None:
            nonlocal errors, rate_limited, release_failures
            while not queue.empty():
                k = queue.get_nowait()
                body = {
                    "agent_id": agent_ids[k % agents],
                    "trace_id": secrets.token_hex(16),
                    "models": [],
                }
                started = time.perf_counter()
                try:
                    # A recognisable request id lets lease_bench --profile pick these out.
                    request_id = {"X-Request-ID": f"lease-{secrets.token_hex(8)}"}
                    response = await client.post("/v1/control/lease", json=body, headers=request_id)
                except httpx.HTTPError:
                    errors += 1
                    continue
                elapsed = (time.perf_counter() - started) * 1000
                if response.status_code == 429:
                    rate_limited += 1
                    continue
                if response.status_code != 200:
                    errors += 1
                    continue
                try:
                    reply = response.json()
                    allowed = reply["verdict"] == "allow"
                    lease_id = reply["lease_id"] if allowed else None
                except (ValueError, KeyError, TypeError):
                    errors += 1
                    continue
                if not allowed:
                    denials.append(elapsed)
                    continue
                grants.append(elapsed)
                try:
                    released = await client.post("/v1/control/release", json={"lease_id": lease_id})
                    if released.status_code != 200 or released.json().get("released") is not True:
                        release_failures += 1
                except (httpx.HTTPError, ValueError, AttributeError):
                    release_failures += 1

        await asyncio.gather(*(worker() for _ in range(concurrency)))
    return ShapeResult(
        granted=len(grants),
        denied=len(denials),
        errors=errors,
        rate_limited=rate_limited,
        release_failures=release_failures,
        p50_ms=statistics.median(grants) if grants else None,
        p95_ms=_p95(grants) if grants else None,
        denied_p50_ms=statistics.median(denials) if denials else None,
    )


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--key", required=True)
    parser.add_argument("--requests", type=int, default=2000)
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--agents", type=int, default=1)
    args = parser.parse_args()
    result = await run_shape(args.url, args.key, args.requests, args.concurrency, args.agents)
    print(
        f"{result.granted} granted, {result.denied} denied, {result.errors} errors, "
        f"{result.release_failures} release failures, {result.rate_limited} rate-limited"
    )
    if result.denied_p50_ms is not None:
        print(f"denials: p50 {result.denied_p50_ms:.1f} ms")
    if result.p50_ms is None or result.p95_ms is None:
        print("no grants to measure")
        return
    print(f"grants: p50 {result.p50_ms:.1f} ms, p95 {result.p95_ms:.1f} ms")


if __name__ == "__main__":
    asyncio.run(main())
