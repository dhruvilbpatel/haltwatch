# Recording model calls

`haltwatch.model_call(provider, model)` wraps one LLM call. Two things happen:

1. **Before** the block runs, Haltwatch checks the agent isn't paused or killed and that the
   run's budget lease covers the call. If not, it raises before your request goes out.
2. **After** the block, it records the tokens you give it, charges the lease, and sends the
   span. The server prices the call from its model price list.

## Let `record()` read the response

```python
with haltwatch.model_call(provider="openai", model="gpt-4o-mini") as call:
    response = client.chat.completions.create(model="gpt-4o-mini", messages=messages)
    call.record(response)
```

`record()` reads token usage, without importing any provider SDK, from:

- OpenAI Chat Completions and Responses API objects,
- Anthropic Messages responses (cache reads and writes included),
- LiteLLM responses,
- the same shapes as plain `dict`s.

It also picks up the response's `model` field, so a request for `gpt-4o` that the provider
answered with `gpt-4o-2024-08-06` is priced as the latter. Input tokens always include cached
ones.

=== "OpenAI"

    ```python
    with haltwatch.model_call(provider="openai", model="gpt-4o") as call:
        call.record(client.responses.create(model="gpt-4o", input="Hello"))
    ```

=== "Anthropic"

    ```python
    with haltwatch.model_call(provider="anthropic", model="claude-sonnet-4-5") as call:
        call.record(
            client.messages.create(model="claude-sonnet-4-5", max_tokens=512, messages=messages)
        )
    ```

=== "LiteLLM"

    ```python
    with haltwatch.model_call(provider="litellm", model="gpt-4o-mini") as call:
        call.record(litellm.completion(model="gpt-4o-mini", messages=messages))
    ```

=== "Async"

    ```python
    async with haltwatch.model_call(provider="openai", model="gpt-4o-mini") as call:
        call.record(await client.chat.completions.create(model="gpt-4o-mini", messages=messages))
    ```

## Other providers: `set_usage()`

For any other client, pass the counts yourself:

```python
with haltwatch.model_call(provider="mistral", model="mistral-large-latest") as call:
    response = mistral.chat.complete(model="mistral-large-latest", messages=messages)
    call.set_usage(
        input_tokens=response.usage.prompt_tokens,
        output_tokens=response.usage.completion_tokens,
        cached_input_tokens=None,
    )
    call.set_model(response.model)  # optional: the model that actually answered
```

## Streaming

Keep the stream inside the block and record the usage once it is complete. With OpenAI, ask
for usage in the stream:

```python
with haltwatch.model_call(provider="openai", model="gpt-4o-mini") as call:
    stream = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=messages,
        stream=True,
        stream_options={"include_usage": True},
    )
    for chunk in stream:
        if chunk.usage:
            call.record(chunk)
        ...
```

## Pricing and currency

- Costs arrive in USD. The worker refreshes model prices daily from a public price list,
  and budgets convert them to the workspace currency with daily ECB rates (override them in
  **Settings → Control**).
- A model Haltwatch has no price for is recorded with its tokens and no cost.
- `provider` is a free-text label (`openai`, `anthropic`, `google`…). It shows on spans and
  helps when two providers sell a model under the same name.

## Without a run

A `model_call()` outside any `run()` becomes a run of its own. That is fine for one-shot
scripts; for agents, open a run so its calls group together and share one lease.
