"""An agent that spends on purpose, for the control demo and the dashboard's end-to-end tests.

    HALTWATCH_URL=http://127.0.0.1:8080 HALTWATCH_API_KEY=hwk_... \
        uv run python examples/demo-agents/plain_python/spender.py --calls 8

Each call reports 1,000 input and 500 output tokens of gpt-4o-mini (no model is called).
Exit code 0 when the run finishes, 3 when Haltwatch stopped it.
"""

import argparse
import sys
import time

import haltwatch

AGENT_NAME = "spender-demo"
MODEL = "gpt-4o-mini"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent", default=AGENT_NAME)
    parser.add_argument("--calls", type=int, default=8)
    parser.add_argument("--sleep", type=float, default=0.0, help="seconds between calls")
    parser.add_argument("--pause-timeout", type=float, default=120.0)
    args = parser.parse_args(argv)
    haltwatch.init(agent=args.agent, pause_timeout=args.pause_timeout)
    try:
        with haltwatch.run(trigger="spender"):
            for n in range(args.calls):
                with haltwatch.model_call(provider="openai", model=MODEL) as call:
                    call.set_usage(input_tokens=1000, output_tokens=500)
                print(f"call {n + 1} done", flush=True)
                if n + 1 < args.calls:
                    time.sleep(args.sleep)
        print("finished", flush=True)
        return 0
    except haltwatch.HaltwatchStop as exc:
        print(f"stopped: {exc}", flush=True)
        return 3
    finally:
        haltwatch.flush()
        haltwatch.shutdown()


if __name__ == "__main__":
    sys.exit(main())
