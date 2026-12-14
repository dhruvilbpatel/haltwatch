# Google ADK

```bash
pip install "haltwatch[google-adk]"
```

Add `HaltwatchPlugin()` to the app's plugins. It covers every agent the runner drives,
sub-agents included.

```python
import asyncio

import haltwatch
from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from haltwatch.adapters.google_adk import HaltwatchPlugin

haltwatch.init(agent="support-bot")
agent = LlmAgent(name="support", model="gemini-2.5-flash", instruction="Answer order questions.")
app = App(name="support", root_agent=agent, plugins=[HaltwatchPlugin()])
runner = Runner(app=app, session_service=InMemorySessionService())


async def main() -> None:
    session = await runner.session_service.create_session(app_name="support", user_id="u1")
    message = types.Content(role="user", parts=[types.Part(text="Where is order A1?")])
    try:
        async for event in runner.run_async(
            user_id="u1", session_id=session.id, new_message=message
        ):
            if event.is_final_response() and event.content and event.content.parts:
                print(event.content.parts[0].text)
    except RuntimeError as err:
        stop = haltwatch.stopped_by(err)  # ADK wraps our stop in a RuntimeError
        if stop is None:
            raise
        print(f"stopped: {stop}")


asyncio.run(main())
```

Set `GOOGLE_API_KEY` for the model.

## Notes

- One `run_async()` (or `run()`) is one run. Closing the generator early ends the run.
- `Runner(..., plugins=[...])` still works, but ADK 2.12 deprecates it.
- Built-in tools that run on Google's side, such as Google Search grounding, are not checked.
- Google ADK can't share an environment with the Haltwatch server; give your agent its own.

See the [adapter API](../../reference/adapters.md#google-adk).
