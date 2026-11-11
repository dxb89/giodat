// `make oidc-refresh-check` (run.sh): one browser, two web app instances behind a round-robin balancer, the mock OIDC
// provider (120 s tokens, rotating refresh tokens): bursts of parallel requests, served by both instances, when a
// refresh is due must keep the user signed in. run.sh counts the refresh requests the provider saw.
import { createRequire } from "node:module";
const { chromium } = createRequire(new URL("../../../apps/web/package.json", import.meta.url))("@playwright/test");   // the web app's Playwright
const base = "http://localhost:3001";
const browser = await chromium.launch();
const page = await (await browser.newContext()).newPage();
await page.goto(`${base}/login`);
await page.getByRole("button", { name: "Sign in with single sign-on" }).click();
await page.waitForURL(/:8090\//);
await page.fill('input[name="username"]', `lb-user-${Date.now()}`);
await page.locator('input[type="submit"], button[type="submit"]').first().click();
await page.waitForURL((u) => u.href.startsWith(base) && !u.pathname.startsWith("/login"), { timeout: 30_000 });
const t0 = Date.now();
console.log(`signed in (${page.url()})`);
const results = [];
for (const at of [65_000, 135_000]) {            // each time the token is within 60 s of expiring
  await page.waitForTimeout(Math.max(0, t0 + at - Date.now()));
  const burst = await page.evaluate(async () => Promise.all(Array.from({ length: 12 }, async () => {
    const r = await fetch("/files", { redirect: "manual", cache: "no-store" });
    return { status: r.type === "opaqueredirect" ? "redirect" : r.status, upstream: r.headers.get("x-upstream") };
  })));
  await page.goto(`${base}/`);
  const signedIn = !new URL(page.url()).pathname.startsWith("/login");
  const upstreams = [...new Set(burst.map((b) => b.upstream).filter(Boolean))];
  results.push({ atS: Math.round((Date.now() - t0) / 1000), statuses: burst.map((b) => b.status), upstreams, signedIn });
  console.log(JSON.stringify(results.at(-1)));
}
await browser.close();
// every request answered (none sent to /login), signed in after each burst, and each burst served by both instances
// (else it proved nothing)
process.exit(results.every((r) => r.signedIn && r.upstreams.length === 2 && r.statuses.every((s) => s === 200)) ? 0 : 1);
