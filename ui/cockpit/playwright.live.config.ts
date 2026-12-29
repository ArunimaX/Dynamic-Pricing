import { defineConfig, devices } from "@playwright/test";

// Dedicated live browser-to-PostgreSQL CT config (ZERO /api/** mocking).
// Callers start PostgreSQL 16 (uc4_ci), FastAPI (127.0.0.1:8000), and Vite (127.0.0.1:5173).
const LIVE_BASE_URL = process.env.LIVE_BASE_URL || "http://127.0.0.1:5173";

export default defineConfig({
  testDir: "./e2e-live",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  forbidOnly: Boolean(process.env.CI),
  timeout: 60_000,
  reporter: [
    ["list"],
    ["html", { outputFolder: "playwright-report-live", open: "never" }],
  ],
  use: {
    baseURL: LIVE_BASE_URL,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    viewport: { width: 1440, height: 900 },
  },
  projects: [
    {
      name: "chromium-live",
      use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 } },
    },
  ],
});
