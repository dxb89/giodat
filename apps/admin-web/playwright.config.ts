import { defineConfig, devices } from "@playwright/test";

// Runs against a running stack (`docker compose up -d --build` from the repo
// root, dev login on); it does not start servers itself.
const baseURL = process.env.ADMIN_URL ?? "http://localhost:3000";
const CI = !!process.env.CI;

export default defineConfig({
  testDir: "./e2e",
  timeout: 90_000, // suspensions and deactivations reach every API process within 30 s
  expect: { timeout: 10_000 },
  fullyParallel: true, // every test uses fresh users in fresh tenants
  forbidOnly: CI,
  retries: CI ? 1 : 0,
  workers: CI ? 2 : undefined,
  reporter: CI ? [["github"], ["html", { open: "never" }]] : [["list"], ["html", { open: "never" }]],
  use: { baseURL, trace: "retain-on-failure", screenshot: "only-on-failure", video: "retain-on-failure" },
  projects: [
    { name: "chromium", use: { ...devices["Desktop Chrome"] } },
    { name: "firefox", use: { ...devices["Desktop Firefox"] } },
    { name: "webkit", use: { ...devices["Desktop Safari"] } },
  ],
});
