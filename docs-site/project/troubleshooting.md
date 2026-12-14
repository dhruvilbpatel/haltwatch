# Troubleshooting

## My agent doesn't show up on the dashboard

Work down this list:

1. **Is the key set in the agent's environment?** Without `HALTWATCH_API_KEY`, `init()` logs
   `HALTWATCH_API_KEY is not set; Haltwatch is disabled for agent '...'` and does nothing.
2. **Is the key right?** A wrong or revoked key gets a 401, and the SDK turns itself off for
   the process. Create a new key under **Settings → API keys** and check it belongs to the
   workspace you're looking at.
3. **Can the agent reach `HALTWATCH_URL`?** If not, the SDK logs one warning naming the
   address and keeps retrying in the background. From the agent's machine:

    ```bash
    curl -fsS "$HALTWATCH_URL/readyz"
    ```

4. **Agent in a container on the same host?** `localhost` inside a container is the
   container. Attach it to `haltwatch_default` and use `HALTWATCH_URL=http://api:8080`.
5. **Did you call `init()` before the work?** Calls made before `init()` aren't reported.
6. **Short script?** Spans are sent in the background. `shutdown()` runs at exit and
   flushes, but a process killed with `os._exit` (multiprocessing workers) skips it: call
   `haltwatch.flush()` first.

Turn on the SDK's logs to see what it is doing:

```python
import logging

logging.getLogger("haltwatch").setLevel(logging.INFO)
logging.basicConfig()
```

## Runs show, but cost is zero

- Did you call `call.record(response)` or `call.set_usage(...)` inside `model_call()`?
  See [Recording model calls](../integrate/model-calls.md).
- Is the model in the price list? The worker refreshes prices daily; an unknown model is
  recorded with tokens and no cost.

## Every call appears twice

You're reporting the same calls two ways: the SDK or adapter **and** the framework's own
OpenTelemetry exporter pointed at Haltwatch, or LangChain's middleware **and** callback
handler. Keep one.

## A pause doesn't stop my agent

- Commands reach the agent at its next check-in, every 5 seconds.
- A pause takes effect at the next run, model or tool call. Code between calls keeps
  running.
- Watch-only (OpenTelemetry) agents can't be paused.

## My agent hangs

It's probably paused and holding (`on_pause="hold"`, the default). Resume it, or use
`on_pause="raise"` for code that must not wait. Check the agent's page and the
**Approvals** page: a tool waiting for approval also waits.

## An agent shows as dead after a deploy

A clean exit, Ctrl+C or SIGTERM marks the agent *stopped*. If your code installs its own
SIGTERM handler, make it exit through normal shutdown (raise `SystemExit`), or call
`haltwatch.shutdown()` in it.

## Telegram alerts don't arrive

- Is `HALTWATCH_TELEGRAM_BOT_TOKEN` set, and did you run `docker compose up -d --wait`
  after setting it?
- Is your account linked (**Account → Link Telegram**) and the incident type on under
  **Alert preferences**?
- "Another Haltwatch is polling this bot" on the Account page: two servers share a token.
  Give each its own bot.
- Check the worker's logs: `docker compose logs worker`.

## Still stuck?

[Open an issue](https://github.com/dhruvilbpatel/haltwatch/issues) with the SDK version
(`haltwatch.__version__`), the server version, your framework and the relevant logs.
