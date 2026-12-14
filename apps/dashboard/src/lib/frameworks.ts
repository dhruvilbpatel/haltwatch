import type { Agent } from "@/api/types";

/** What Haltwatch can control per framework. The README's "Framework support"
 * table is generated from this list, and a test keeps the two equal. */
export type Mark = "✓" | "!" | "✗" | "?";
export interface Limit {
  mark: Mark;
  text: string;
}
export interface FrameworkInfo {
  key: string;
  label: string;
  tested: string;
  install: string | null;
  example: string | null;
  model: Limit;
  tools: Limit;
  approvals: Limit;
  note: string | null;
}

const BEFORE: Limit = { mark: "✓", text: "Checked before each call" };
const APPROVALS: Limit = { mark: "✓", text: "Telegram and dashboard" };

export const FRAMEWORKS: FrameworkInfo[] = [
  {
    key: "python",
    label: "Plain Python",
    tested: "—",
    install: "haltwatch",
    example: "examples/demo-agents/plain_python",
    model: BEFORE,
    tools: BEFORE,
    approvals: APPROVALS,
    note: null,
  },
  {
    key: "langgraph",
    label: "LangChain / LangGraph",
    tested: "langchain 1.4.6, langgraph 1.2.16",
    install: "haltwatch[langchain]",
    example: "examples/demo-agents/langgraph",
    model: BEFORE,
    tools: BEFORE,
    approvals: APPROVALS,
    note: "Hand-built graphs with only the callback handler: a denied tool stops the run",
  },
  {
    key: "pydantic-ai",
    label: "Pydantic AI",
    tested: "pydantic-ai-slim 2.57.0",
    install: "haltwatch[pydantic-ai]",
    example: "examples/demo-agents/pydantic_ai",
    model: BEFORE,
    tools: BEFORE,
    approvals: APPROVALS,
    note: null,
  },
  {
    key: "openai-agents",
    label: "OpenAI Agents SDK",
    tested: "openai-agents 0.24.0",
    install: "haltwatch[openai-agents]",
    example: "examples/demo-agents/openai_agents",
    model: BEFORE,
    tools: { mark: "✓", text: "Function tools checked before each call" },
    approvals: APPROVALS,
    note: "Hosted tools (web search, code interpreter) are not checked",
  },
  {
    key: "google-adk",
    label: "Google ADK",
    tested: "2.12.0",
    install: "haltwatch[google-adk]",
    example: "examples/demo-agents/google_adk",
    model: BEFORE,
    tools: BEFORE,
    approvals: APPROVALS,
    note: "Built-in tools that run on Google's side, such as Google Search grounding, are not checked.",
  },
  {
    key: "crewai",
    label: "CrewAI",
    tested: "1.15.28",
    install: "haltwatch[crewai]",
    example: "examples/demo-agents/crewai",
    model: BEFORE,
    tools: BEFORE,
    approvals: APPROVALS,
    note: "A stop that lands at a tool takes effect at the next model call.",
  },
  {
    key: "claude-agent",
    label: "Claude Agent SDK",
    tested: "0.2.168",
    install: "haltwatch[claude-agent]",
    example: "examples/demo-agents/claude_agent",
    model: {
      mark: "!",
      text: "Checked between turns; query() is also capped by the SDK's budget limit",
    },
    tools: { mark: "✓", text: "Checked before each call, including built-in tools" },
    approvals: APPROVALS,
    note: "One long reply can slightly overshoot a run budget before the SDK's cap stops it.",
  },
  {
    key: "otel",
    label: "OpenTelemetry only",
    tested: "—",
    install: null,
    example: null,
    model: { mark: "✗", text: "Watch only" },
    tools: { mark: "✗", text: "Watch only" },
    approvals: { mark: "✗", text: "Not available" },
    note: "Haltwatch records runs, tokens and cost; pause, kill, budgets and approvals need the SDK",
  },
];

const UNKNOWN: Omit<FrameworkInfo, "key" | "label"> = {
  tested: "—",
  install: null,
  example: null,
  model: { mark: "?", text: "Unknown" },
  tools: { mark: "?", text: "Unknown" },
  approvals: { mark: "?", text: "Unknown" },
  note: "Not a framework Haltwatch knows; limits unknown",
};

function byKey(key: string): FrameworkInfo | undefined {
  return FRAMEWORKS.find((info) => info.key === key);
}

export function frameworkFor(agent: Pick<Agent, "connection" | "framework">): FrameworkInfo {
  if (agent.connection === "otel") return byKey("otel")!;
  const key = agent.framework ?? "python";
  return byKey(key) ?? { key, label: key, ...UNKNOWN };
}

const code = (text: string | null) => (text ? `\`${text}\`` : "—");
const limit = (value: Limit) => `${value.mark} ${value.text}`;

export function supportTableMarkdown(): string[] {
  return [
    "| Framework | Tested versions | Install | Model calls | Tool calls | Approvals | Limits |",
    "| --- | --- | --- | --- | --- | --- | --- |",
    ...FRAMEWORKS.map(
      (f) =>
        `| ${f.label} | ${f.tested} | ${code(f.install)} | ${limit(f.model)} | ${limit(f.tools)} | ${limit(f.approvals)} | ${f.note ?? "—"} |`,
    ),
  ];
}
