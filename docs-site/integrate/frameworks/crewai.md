# CrewAI

```bash
pip install "haltwatch[crewai]"
```

CrewAI's hooks are process-wide, so call `install()` **once, at startup**:

```python
import haltwatch
from crewai import Agent, Crew, Task
from crewai.hooks import HookAborted
from haltwatch.adapters.crewai import install

haltwatch.init(agent="support-bot")
install()  # once, at startup

analyst = Agent(
    role="Support analyst",
    goal="Answer order questions",
    backstory="You know the order system.",
    llm="gpt-4o-mini",
)
task = Task(description="Where is order A1?", expected_output="A short answer", agent=analyst)
crew = Crew(agents=[analyst], tasks=[task])

try:
    print(crew.kickoff())
except HookAborted as err:
    stop = haltwatch.stopped_by(err)  # our stop is the error's __cause__
    if stop is None:
        raise
    print(f"stopped: {stop}")
```

Set `OPENAI_API_KEY` for the model above. One `kickoff()` is one run; `kickoff_for_each`
copies the crew per input, so each input is its own run.

## Things to know

- **Size.** CrewAI is about 770 MB installed, so give it its own environment.
- **Conflicts.** It can't share an environment with the OpenAI Agents SDK or with the
  Haltwatch server.
- **Process-wide.** Calling `install()` again only replaces `summaries`; `uninstall()`
  removes exactly what it added.
- **Telemetry.** Turn off CrewAI's own telemetry with `CREWAI_DISABLE_TELEMETRY=true`.
- **Stops at a tool.** A stop that lands at a tool skips it, and takes effect at the next
  model call.
- **Failing tools.** A failing tool's span has no error type, because CrewAI turns the
  exception into text before Haltwatch sees it.
- **Parallel kickoffs.** Two kickoffs of the same crew object at the same moment share one
  run. Use separate crew objects, or `kickoff_for_each`.

See the [adapter API](../../reference/adapters.md#crewai).
