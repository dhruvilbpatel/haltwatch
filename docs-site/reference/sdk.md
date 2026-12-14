# SDK API

Everything below is importable from the top-level `haltwatch` package. These pages are
generated from the SDK's source code.

```python
import haltwatch

haltwatch.__version__   # "0.1.0"
```

## Setup

::: haltwatch.api.init

::: haltwatch.api.flush

::: haltwatch.api.shutdown

::: haltwatch.api.stats
    options:
      show_docstring_description: false

`stats()` returns `{"internal_errors": int, "dropped_spans": int}`: the number of SDK errors
caught and logged so far, and spans dropped because the send queue was full.

## Runs, tools and model calls

::: haltwatch.api.run

::: haltwatch.api.tool

::: haltwatch.api.model_call

::: haltwatch.api.ModelCall
    options:
      members: [record, set_usage, set_model]

## Stops

::: haltwatch.errors.stopped_by

See [Exceptions](exceptions.md) for the classes.
