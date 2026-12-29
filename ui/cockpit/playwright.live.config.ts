import { defineConfig, devices } from "@playwright/test";

// Separate LIVE full-stack Playwright config (ZERO mocked API routes!).
// Started and configured by scripts/run_live_fullstack_acceptance.py.
const BASE_URL = process.env.LIVE_BASE_URL || "http://127.0.0.1:5175";

export default defineConfig({
  testDir: "./e2e-live",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  use: {
    baseURL: BASE_URL,
    trace: "retain-on-failure",
    viewport: { width: 1440, height: 900 },
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 } },
    },
  ],
});
