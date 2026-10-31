import { defineConfig, devices } from "@playwright/test";

// Runs against a running stack (`docker compose up -d --build` from the repo
// root); it does not start servers itself. See e2e/README.md.
const baseURL = process.env.WEB_URL ?? "http://localhost:3001";
const CI = !!process.env.CI;

export default defineConfig({
  testDir: "./e2e",
  globalSetup: "./e2e/global-setup.ts",
  // A file goes through scan → extract → index; ClamAV and the embedder make
  // that seconds, not milliseconds. Specs with several pipeline passes raise it.
  timeout: 180_000,
  expect: { timeout: 10_000 },
  fullyParallel: true, // every test signs in as a fresh user in a fresh tenant
  forbidOnly: CI,
  retries: CI ? 1 : 0,
  workers: CI ? 2 : undefined,
  reporter: CI ? [["github"], ["html", { open: "never" }]] : [["list"], ["html", { open: "never" }]],
  use: {
    baseURL,
    acceptDownloads: true,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    video: "retain-on-failure",
  },
  projects: [
    { name: "chromium", use: { ...devices["Desktop Chrome"] } },
    { name: "firefox", use: { ...devices["Desktop Firefox"] } },
    { name: "webkit", use: { ...devices["Desktop Safari"] } },
  ],
});
