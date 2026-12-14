"""An agent that loops on purpose, for the loop-detection demo and the end-to-end tests.

    HALTWATCH_URL=http://127.0.0.1:8080 HALTWATCH_API_KEY=hwk_... \
        uv run python examples/demo-agents/plain_python/looper.py

It calls the same tool with the same input over and over. Haltwatch pauses it after 5
identical calls (the default threshold); the next call holds until an owner resumes it from
the dashboard, and then the count starts again. With --forever it only checks in, with no
run, so killing the process shows a dead always-on agent.
Exit code 0 when the run finishes, 3 when Haltwatch stopped it.
"""

import argparse
import sys
import time

import haltwatch

AGENT_NAME = "looper-demo"


@haltwatch.tool
def search(query: str) -> str:
    return f"no results for {query!r}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent", default=AGENT_NAME)
    parser.add_argument("--calls", type=int, default=200)
    parser.add_argument("--sleep", type=float, default=0.5, help="seconds between calls")
    parser.add_argument("--pause-timeout", type=float, default=600.0)
    parser.add_argument("--forever", action="store_true", help="only check in, never run")
    args = parser.parse_args(argv)
    haltwatch.init(agent=args.agent, pause_timeout=args.pause_timeout)
    try:
        if args.forever:
            print("checking in", flush=True)
            while True:
                time.sleep(1)
        with haltwatch.run(trigger="looper"):
            for n in range(args.calls):
                search("weather in Pune")
                print(f"call {n + 1} done", flush=True)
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
