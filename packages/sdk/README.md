# Haltwatch Python SDK

Budgets, health checks and approvals for AI agents, whatever they're built with.

This package connects an agent to a [Haltwatch](https://github.com/dhruvilbpatel/haltwatch)
server: it stops a run before it passes its budget, reports health so dead and looping agents
open an incident, and asks a person before a risky tool runs.

```bash
pip install haltwatch
```

```python
import haltwatch

haltwatch.init(agent="support-bot")  # reads HALTWATCH_URL and HALTWATCH_API_KEY
```

`HALTWATCH_URL` defaults to `http://localhost:8080`, a Haltwatch server you run yourself with
Docker. Setup, framework recipes and the API reference are in the
[documentation](https://dhruvilbpatel.github.io/haltwatch/); the server is in the
[main repository](https://github.com/dhruvilbpatel/haltwatch).

MIT licensed.
