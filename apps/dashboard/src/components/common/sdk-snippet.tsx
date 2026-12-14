export function SdkSnippet({ apiKey }: { apiKey?: string }) {
  const origin = typeof window === "undefined" ? "http://127.0.0.1:8080" : window.location.origin;
  const shell = [
    "# The SDK lives in packages/sdk of the Haltwatch repository (PyPI comes later).",
    "pip install ./packages/sdk",
    `export HALTWATCH_URL=${origin}`,
    `export HALTWATCH_API_KEY=${apiKey ?? "hwk_..."}`,
  ].join("\n");
  const python = [
    "import haltwatch",
    "",
    'haltwatch.init(agent="my-agent")',
    "",
    'with haltwatch.run(trigger="manual"):',
    "    ...  # your agent's model and tool calls",
  ].join("\n");
  return (
    <div className="grid gap-2 text-left">
      <pre className="overflow-x-auto rounded-md bg-muted p-3 font-mono text-xs">{shell}</pre>
      <pre className="overflow-x-auto rounded-md bg-muted p-3 font-mono text-xs">{python}</pre>
    </div>
  );
}
