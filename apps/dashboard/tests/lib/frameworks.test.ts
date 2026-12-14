import { FRAMEWORKS, frameworkFor, supportTableMarkdown } from "@/lib/frameworks";

test("known frameworks, OTel agents and unknown names", () => {
  expect(frameworkFor({ connection: "sdk", framework: "langgraph" }).label).toBe("LangChain / LangGraph");
  expect(frameworkFor({ connection: "sdk", framework: "python" }).label).toBe("Plain Python");
  expect(frameworkFor({ connection: "sdk", framework: null }).label).toBe("Plain Python");
  const otel = frameworkFor({ connection: "otel", framework: null });
  expect(otel.label).toBe("OpenTelemetry only");
  expect(otel.model).toEqual({ mark: "✗", text: "Watch only" });
  const unknown = frameworkFor({ connection: "sdk", framework: "my-own" });
  expect(unknown.label).toBe("my-own");
  expect(unknown.tools).toEqual({ mark: "?", text: "Unknown" });
});

test("every row says what it can do in words, not marks alone", () => {
  for (const info of FRAMEWORKS) {
    for (const limit of [info.model, info.tools, info.approvals]) {
      expect(limit.text.length).toBeGreaterThan(3);
      expect(limit.text.trim()).not.toBe("");
      expect(["✓", "!", "✗", "?"]).not.toContain(limit.text.trim()[0]);
    }
  }
});

test("the support table renders one markdown row per framework", () => {
  const lines = supportTableMarkdown();
  expect(lines[0]).toBe(
    "| Framework | Tested versions | Install | Model calls | Tool calls | Approvals | Limits |",
  );
  expect(lines).toHaveLength(2 + FRAMEWORKS.length);
});

test("Google ADK, CrewAI and Claude Agent SDK sit after OpenAI Agents and before OpenTelemetry", () => {
  const keys = FRAMEWORKS.map((info) => info.key);
  expect(keys.slice(3)).toEqual(["openai-agents", "google-adk", "crewai", "claude-agent", "otel"]);
  const adk = frameworkFor({ connection: "sdk", framework: "google-adk" });
  expect(adk.label).toBe("Google ADK");
  expect(adk.tested).toBe("2.12.0");
  expect(adk.install).toBe("haltwatch[google-adk]");
  expect(adk.example).toBe("examples/demo-agents/google_adk");
  expect(adk.model.mark).toBe("✓");
  const crew = frameworkFor({ connection: "sdk", framework: "crewai" });
  expect(crew.tested).toBe("1.15.28");
  expect(crew.note).toBe("A stop that lands at a tool takes effect at the next model call.");
  const claude = frameworkFor({ connection: "sdk", framework: "claude-agent" });
  expect(claude.label).toBe("Claude Agent SDK");
  expect(claude.tested).toBe("0.2.168");
  expect(claude.model).toEqual({
    mark: "!",
    text: "Checked between turns; query() is also capped by the SDK's budget limit",
  });
  expect(claude.tools.mark).toBe("✓");
});

test("the first frameworks' rows carry the bumped tested versions", () => {
  const tested = (key: string) => frameworkFor({ connection: "sdk", framework: key }).tested;
  expect(tested("langgraph")).toBe("langchain 1.4.6, langgraph 1.2.16");
  expect(tested("pydantic-ai")).toBe("pydantic-ai-slim 2.57.0");
  expect(tested("openai-agents")).toBe("openai-agents 0.24.0");
});
