# Adapters API

Import only the adapter you use; `haltwatch.adapters` itself imports none of them. Each one
needs its framework installed (see [Frameworks](../integrate/frameworks/index.md)).

Every adapter takes `summaries`: a mapping from tool name to either a function of the tool's
arguments returning the text an approver sees, or `False` to share no arguments.

## LangChain / LangGraph

::: haltwatch.adapters.langchain.HaltwatchMiddleware
    options:
      show_root_heading: true
      members: false
      heading_level: 3

::: haltwatch.adapters.langchain.HaltwatchCallbackHandler
    options:
      members: false
      heading_level: 3

::: haltwatch.adapters.langchain.haltwatch_tool_wrapper
    options:
      heading_level: 3

::: haltwatch.adapters.langchain.haltwatch_atool_wrapper
    options:
      heading_level: 3

## Pydantic AI

::: haltwatch.adapters.pydantic_ai.HaltwatchCapability
    options:
      members: false
      heading_level: 3

## OpenAI Agents SDK

::: haltwatch.adapters.openai_agents.HaltwatchHooks
    options:
      members: false
      heading_level: 3

## Google ADK

::: haltwatch.adapters.google_adk.HaltwatchPlugin
    options:
      members: false
      heading_level: 3

## CrewAI

::: haltwatch.adapters.crewai.install
    options:
      heading_level: 3

::: haltwatch.adapters.crewai.uninstall
    options:
      heading_level: 3

## Claude Agent SDK

::: haltwatch.adapters.claude_agent.query
    options:
      heading_level: 3

::: haltwatch.adapters.claude_agent.HaltwatchClient
    options:
      members: false
      heading_level: 3
