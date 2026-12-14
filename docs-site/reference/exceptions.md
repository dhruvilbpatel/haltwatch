# Exceptions

The exceptions Haltwatch raises on purpose. They are the only exceptions the SDK lets reach
your agent; every other SDK failure is caught and logged.

```text
Exception
└── HaltwatchStop
    ├── AgentPaused
    ├── AgentKilled
    ├── BudgetExceeded
    ├── HaltwatchUnavailable
    └── ToolDenied
```

See [Handling stops](../integrate/handling-stops.md) for where each is raised and how to
catch it.

::: haltwatch.errors.HaltwatchStop

::: haltwatch.errors.AgentPaused

::: haltwatch.errors.AgentKilled

::: haltwatch.errors.BudgetExceeded

::: haltwatch.errors.HaltwatchUnavailable

::: haltwatch.errors.ToolDenied
