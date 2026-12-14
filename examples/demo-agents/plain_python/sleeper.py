"""An agent that goes quiet in the middle of a run, for the demo's stuck-run alert.

    HALTWATCH_URL=http://127.0.0.1:8080 HALTWATCH_API_KEY=hwk_... \
        uv run python examples/demo-agents/plain_python/sleeper.py --sleep-minutes 30

It makes one call of 1,000 input and 500 output tokens of gpt-4o-mini (no model is called),
prints "sleeping", then sleeps with no further calls while the run stays open.
Exit code 0 when it finishes, 3 when Haltwatch stopped it.
"""

import argparse
import sys
import time

import haltwatch

AGENT_NAME = "sleeper-demo"
MODEL = "gpt-4o-mini"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent", default=AGENT_NAME)
    parser.add_argument("--sleep-minutes", type=float, default=30.0)
    parser.add_argument("--pause-timeout", type=float, default=120.0)
    args = parser.parse_args(argv)
    haltwatch.init(agent=args.agent, pause_timeout=args.pause_timeout)
    try:
        with haltwatch.run(trigger="sleeper"):
            with haltwatch.model_call(provider="openai", model=MODEL) as call:
                call.set_usage(input_tokens=1000, output_tokens=500)
            print("sleeping", flush=True)
            time.sleep(args.sleep_minutes * 60)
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
