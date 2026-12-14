// Fails when an entry chunk in dist/ is bigger than 500 KB (lazy route chunks are not counted).
import { readFileSync, statSync } from "node:fs";
import path from "node:path";

const DIST = path.resolve(import.meta.dirname, "../dist");
const LIMIT = 500 * 1024;
const html = readFileSync(path.join(DIST, "index.html"), "utf8");
const entries = [...html.matchAll(/<script[^>]*type="module"[^>]*src="\/(assets\/[^"]+\.js)"/g)].map(
  (match) => match[1],
);
if (entries.length === 0) {
  console.error("No module entry script found in dist/index.html");
  process.exit(1);
}
let failed = false;
for (const entry of entries) {
  const size = statSync(path.join(DIST, entry)).size;
  const kb = (size / 1024).toFixed(1);
  if (size > LIMIT) {
    console.error(`${entry} is ${kb} KB; the limit is 500 KB`);
    failed = true;
  } else {
    console.log(`${entry}: ${kb} KB (limit 500 KB)`);
  }
}
process.exit(failed ? 1 : 0);
