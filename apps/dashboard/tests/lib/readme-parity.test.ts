import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { supportTableMarkdown } from "@/lib/frameworks";

test("the README's framework support table matches the dashboard's", () => {
  const readme = readFileSync(resolve(__dirname, "../../../../README.md"), "utf8");
  const start = readme.indexOf("<!-- framework-support:start -->");
  const end = readme.indexOf("<!-- framework-support:end -->");
  expect(start).toBeGreaterThan(-1);
  expect(end).toBeGreaterThan(start);
  const table = readme
    .slice(start, end)
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line.startsWith("|"));
  expect(table).toEqual(supportTableMarkdown());
});
