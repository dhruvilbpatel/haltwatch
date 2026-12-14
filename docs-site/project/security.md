# Security

## What Haltwatch stores

- **Names, tokens, cost, timing and status** of runs, model calls and tool calls.
- **Not the content** of known prompt and output attributes: they are removed from spans when
  they arrive (for example `gen_ai.input.messages`, `gen_ai.output.messages`,
  `gen_ai.prompt`).
- **Approval previews**, redacted: values of secret-looking keys are masked at any depth and
  the preview is capped at about 1 KB. The stored preview is wiped 30 days after the
  decision. Use `summary=` or `summary=False` on a tool to share less.

## Keys and sign-in

- **API keys are stored hashed.** The full key is shown once, when you create it.
- The API binds to `127.0.0.1` by default. Expose it only through a TLS reverse proxy, with
  `HALTWATCH_COOKIE_SECURE=true` ([HTTPS and reverse proxy](../self-hosting/https.md)).
- Sign-in attempts, password changes and Telegram link codes are rate limited.

## Reporting a vulnerability

--8<-- "SECURITY.md:5:"
