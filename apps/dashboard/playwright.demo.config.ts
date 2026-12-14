import { defineConfig, devices } from "@playwright/test";

/**
 * The acceptance run's dashboard checks, against a
 * running demo stack: tests/acceptance/test_f12_dashboard.py and test_nfr.py run
 *   DEMO_URL=http://127.0.0.1:<port> DEMO_LOGIN_FILE=<path> \
 *     npx playwright test -c playwright.demo.config.ts
 * No webServer: the stack is already up. The login file is read in the specs, never logged.
 */
const DEMO_URL = process.env.DEMO_URL;
if (!DEMO_URL) throw new Error("set DEMO_URL to the demo stack's URL");

export default defineConfig({
  testDir: "./e2e-demo",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 90_000,
  reporter: "list",
  use: {
    baseURL: DEMO_URL,
    trace: "off",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
});
