# Python SDK

The `haltwatch` package connects a Python agent to Haltwatch. It needs Python 3.12 or newer,
and its only dependency is `httpx`.

```bash
pip install haltwatch          # or: uv add haltwatch
```

Using LangChain, Pydantic AI, the OpenAI Agents SDK, Google ADK, CrewAI or the Claude Agent
SDK? The [framework adapters](frameworks/index.md) do the wrapping on this page for you.
Read on anyway: `init()` and the environment are the same everywhere.

## 1. Configure

The SDK reads its settings from the environment, or from the arguments of `init()`:

| Variable | `init()` argument | Purpose |
| --- | --- | --- |
| `HALTWATCH_URL` | `url=` | Your Haltwatch's address. Default `http://localhost:8080` |
| `HALTWATCH_API_KEY` | `api_key=` | A workspace API key (`hwk_...`). Without it the SDK does nothing |
| `HALTWATCH_FAILURE_MODE` | `failure_mode=` | `fail_open` (default) or `fail_closed`, until the agent first reaches Haltwatch |

```bash
export HALTWATCH_URL=https://haltwatch.example.com
export HALTWATCH_API_KEY=hwk_...
```

!!! tip "Agents in Docker on the same host"
    A container can't reach the host's `127.0.0.1:8080`. Attach the agent's container to the
    stack's network (`haltwatch_default`) and use `HALTWATCH_URL=http://api:8080`.

## 2. `init()` once, at startup

```python
import haltwatch

haltwatch.init(agent="invoice-bot")
```

`agent` is the name the dashboard shows. Call `init()` once per process, before the agent
does any work. The other options:

```python
haltwatch.init(
    agent="invoice-bot",
    url="https://haltwatch.example.com",   # instead of HALTWATCH_URL
    api_key="hwk_...",                     # instead of HALTWATCH_API_KEY
    on_pause="hold",                        # or "raise": see Pause, resume and kill
    pause_timeout=1800.0,                   # seconds a paused call waits before AgentPaused
    failure_mode="fail_closed",             # a hint until the dashboard's mode is known
)
```

Without an API key `init()` logs one warning and Haltwatch stays off: every decorator and
context manager below just runs your code. That makes it safe to leave in code that also runs
on laptops and in tests.

## 3. Mark runs

A run is one piece of work. Use `run()` as a context manager or a decorator, on sync or async
code:

=== "Context manager"

    ```python
    with haltwatch.run(trigger="cron"):
        do_the_work()

    async with haltwatch.run(trigger="webhook", name="handle order"):
        await do_the_work()
    ```

=== "Decorator"

    ```python
    @haltwatch.run
    def handle(ticket): ...


    @haltwatch.run(trigger="queue")
    async def handle_message(message): ...
    ```

`trigger` is a short free-text label (up to 100 characters) the dashboard shows next to the
run, such as `cron`, `webhook` or `manual`. `name` overrides the root span's name.

## 4. Mark tools

Decorate each function the agent can call as a tool. Haltwatch checks it before it runs:
tool rules, approvals, pause and kill, loops.

```python
@haltwatch.tool
def search(query: str) -> list[str]: ...


@haltwatch.tool(name="crm.lookup")          # the name rules match against
async def lookup(customer_id: str) -> dict: ...


@haltwatch.tool(summary=lambda to, subject, **_: f"Email to {to}: {subject}")
def send_email(to: str, subject: str, body: str) -> str: ...


@haltwatch.tool(summary=False)              # approvers see no arguments at all
def rotate_keys(vault: str) -> None: ...
```

Methods work too; `self` and `cls` are left out of what Haltwatch fingerprints and shows.
`summary` controls what an approver sees: see
[Tool rules and approvals](../guides/tool-rules.md#privacy).

## 5. Record model calls

Wrap each LLM call in `model_call()`. Haltwatch checks the budget **before** the block runs,
and records tokens from the response:

```python
with haltwatch.model_call(provider="openai", model="gpt-4o") as call:
    response = client.chat.completions.create(model="gpt-4o", messages=messages)
    call.record(response)
```

[Recording model calls](model-calls.md) covers providers, `set_usage()` and async.

## A complete agent

```python
import haltwatch
from openai import OpenAI

client = OpenAI()
haltwatch.init(agent="invoice-bot")


@haltwatch.tool
def unpaid_invoices() -> list[str]:
    return ["INV-001", "INV-007"]


@haltwatch.tool(summary=lambda to, subject, **_: f"Email to {to}: {subject}")
def send_reminder(to: str, subject: str, body: str) -> None: ...


@haltwatch.run(trigger="cron")
def nightly() -> None:
    for invoice in unpaid_invoices():
        with haltwatch.model_call(provider="openai", model="gpt-4o-mini") as call:
            reply = client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": f"Write a reminder for {invoice}"}],
            )
            call.record(reply)
        try:
            send_reminder("billing@acme.com", f"Reminder: {invoice}", reply.choices[0].message.content)
        except haltwatch.ToolDenied as denied:
            print(f"not sent: {denied}")


if __name__ == "__main__":
    try:
        nightly()
    except haltwatch.HaltwatchStop as stop:
        print(f"Haltwatch stopped the run: {stop}")
```

## Threads, processes and shutdown

- **Threads.** New threads don't inherit the current run. Start them with
  `contextvars.copy_context().run(...)` to keep their calls inside it:

    ```python
    import contextvars
    from concurrent.futures import ThreadPoolExecutor

    with haltwatch.run():
        ctx = contextvars.copy_context()
        with ThreadPoolExecutor() as pool:
            pool.submit(ctx.run, search, "overdue")
    ```

    `asyncio` tasks copy the context on their own, so `asyncio.gather()` inside a run just
    works.

- **Forked processes.** After `fork()` the child starts its own background threads for the
  same agent, with its own leases.
- **Multiprocessing.** Call `haltwatch.flush()` before a worker process exits: `atexit`
  doesn't run on `os._exit`.
- **Shutdown.** `haltwatch.shutdown()` runs on its own at interpreter exit. A clean exit,
  Ctrl+C or SIGTERM marks the agent *stopped*, not dead. Call `flush(timeout)` yourself if
  you need to be sure spans have been sent at a point in your code.
- **Generators.** Generator functions are not traced; a decorated generator runs untraced
  with a warning.

## The SDK never breaks your agent

The SDK catches and logs its own errors. The only exceptions it raises into your code are
the deliberate stops, all subclasses of [`HaltwatchStop`](../reference/exceptions.md). If it
can't reach `HALTWATCH_URL`, it logs one warning naming the address and keeps retrying in the
background. `haltwatch.stats()` returns counters you can export to your own monitoring:

```python
>>> haltwatch.stats()
{'internal_errors': 0, 'dropped_spans': 0}
```

## Next

- [Handling stops](handling-stops.md): what to catch, and where.
- [SDK API reference](../reference/sdk.md): every function and argument.
