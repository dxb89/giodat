import { randomBytes } from "node:crypto";

import { test as base, expect, type Browser, type Locator, type Page } from "@playwright/test";

/** Scan → extract → index. Generous: ClamAV and the embedder are slow on a cold stack. */
export const PIPELINE_TIMEOUT = 120_000;
/** Origin the browser uploads to (presigned URLs); used to intercept uploads. */
export const STORAGE_ORIGIN = process.env.E2E_STORAGE_ORIGIN ?? "http://localhost:8333";

export const hex = (bytes: number) => randomBytes(bytes).toString("hex");

/** A made-up word only this test's documents contain, so search and ask
 *  results don't depend on anything else in the index. */
export const uniqueWord = (prefix = "zebu") => `${prefix}${hex(4)}`;

export type TestUser = { userId: string; tenantId: string; name: string; email: string };

/** Fresh user; pass `tenantId` to put several users in one organisation. */
export function newUser(name = "E2E User", tenantId = `t${hex(6)}`): TestUser {
  const userId = `u${hex(6)}`;
  return { userId, tenantId, name, email: `${userId}@${tenantId}.test` };
}

/** Fills and submits the dev login form on the current page. */
export async function submitDevLogin(page: Page, user: TestUser): Promise<void> {
  await page.getByLabel("User id", { exact: true }).fill(user.userId);
  await page.getByLabel("Organisation (tenant) id", { exact: true }).fill(user.tenantId);
  await page.getByLabel("Name", { exact: true }).fill(user.name);
  await page.getByLabel("Email", { exact: true }).fill(user.email);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
}

/** Signs in through the dev login form (needs ALLOW_DEV_LOGIN on the web app). */
export async function signIn(page: Page, user: TestUser): Promise<void> {
  await page.goto("/login");
  await submitDevLogin(page, user);
  await expect(page).toHaveURL(/\/files$/);
}

/** A second signed-in browser (separate cookies), for multi-user tests. */
export async function signedInPage(browser: Browser, user: TestUser): Promise<Page> {
  const context = await browser.newContext();
  const page = await context.newPage();
  await signIn(page, user);
  return page;
}

export type FileSpec = { name: string; mimeType: string; body: string | Buffer };

export const text = (name: string, body: string): FileSpec => ({ name, mimeType: "text/plain", body });

/** Picks files through the upload widget's <input type=file> (same code path as drag and drop). */
export async function chooseFiles(scope: Page | Locator, files: FileSpec[]): Promise<void> {
  await scope.locator('input[type="file"]').first().setInputFiles(
    files.map((f) => ({ name: f.name, mimeType: f.mimeType, buffer: Buffer.from(f.body) })),
  );
}

export const uploadRow = (scope: Page | Locator, name: string) =>
  scope.locator(".upload-row").filter({ hasText: name });

/** Waits until the upload row settles, then checks it settled the way we expect.
 *  Fails as soon as the row turns red, with the row's message, rather than
 *  waiting out the timeout. */
export async function expectUpload(
  scope: Page | Locator,
  name: string,
  outcome: { tone: "ok" | "error" | "muted"; text: string | RegExp },
): Promise<Locator> {
  const row = uploadRow(scope, name);
  await expect(row).toHaveClass(/upload-row (ok|error|muted)/, { timeout: PIPELINE_TIMEOUT });
  const message = await row.innerText();
  expect(await row.getAttribute("class"), `upload of ${name} ended as: ${message}`).toContain(outcome.tone);
  await expect(row).toContainText(outcome.text);
  return row;
}

/** A card on the file page, found by its heading ("Versions", "Sharing", ...). */
export const section = (page: Page, heading: string) =>
  page.locator("section.card").filter({ has: page.getByRole("heading", { level: 2, name: heading, exact: true }) });

export const fileRow = (page: Page, name: string) => page.locator("table tbody tr").filter({ hasText: name });

/** Search until the file shows up. Elasticsearch refreshes about once a second,
 *  so a just-indexed file can take a moment to be searchable. */
export async function searchUntilFound(page: Page, query: string, filename: string): Promise<Locator> {
  const result = page.locator(".results li").filter({ has: page.locator(".result-title", { hasText: filename }) });
  await expect(async () => {
    await page.goto(`/search?q=${encodeURIComponent(query)}`);
    await expect(result).toBeVisible({ timeout: 1_000 });
  }).toPass({ timeout: 30_000, intervals: [500, 1_000, 2_000] });
  return result;
}

/** Search and expect `word` nowhere in the results: hybrid search always returns
 *  the nearest documents, so this (not "No matches.") is how to check that an old
 *  version's text isn't served. No polling needed: the API serves only current versions. */
export async function expectNotInResults(page: Page, query: string, word: string): Promise<void> {
  await page.goto(`/search?q=${encodeURIComponent(query)}`);
  await expect(page.getByRole("heading", { name: "Search", level: 1 })).toBeVisible();
  await expect(page.locator("main")).not.toContainText(word);
}

/** Search and expect no hits (only when the user can see no documents at all). No polling needed: the API re-checks access and
 *  the current version in Postgres, so stale index entries never show. */
export async function expectNoResults(page: Page, query: string): Promise<void> {
  await page.goto(`/search?q=${encodeURIComponent(query)}`);
  await expect(page.getByText("No matches.")).toBeVisible();
}

/** Linux WebKit (what Playwright runs) shows text/plain attachments inline and
 *  ignores Content-Disposition, so it never fires a download event there (Safari
 *  on macOS downloads them; Chromium and Firefox do too). Download checks skip it. */
export const downloadsTextInline = (browserName: string) => browserName === "webkit";

/** Accept the next window.confirm() (Playwright dismisses dialogs by default). */
export function acceptNextDialog(page: Page): void {
  page.once("dialog", (dialog) => void dialog.accept());
}

/** Every test gets a fresh user in a fresh tenant and a page signed in as them. */
export const test = base.extend<{ user: TestUser }>({
  user: async ({}, use) => {
    await use(newUser());
  },
  page: async ({ page, user }, use) => {
    await signIn(page, user);
    await use(page);
  },
});

export { expect };
