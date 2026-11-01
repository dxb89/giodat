import type { Page } from "@playwright/test";

import {
  PIPELINE_TIMEOUT, chooseFiles, section, expect, expectNotInResults, expectUpload, fileRow, searchUntilFound, test, text,
  uniqueWord,
} from "./fixtures";

// First cell reads "v2 current", "v1", ... (\b so v1 doesn't match v10)
const versionRow = (page: Page, n: number) =>
  section(page, "Versions").locator("tbody tr")
    .filter({ has: page.locator("td:first-child", { hasText: new RegExp(`^v${n}\\b`) }) });

/** New versions are processed asynchronously; reload until version n is current. */
async function waitUntilCurrent(page: Page, n: number): Promise<void> {
  await expect(async () => {
    await page.reload();
    await expect(versionRow(page, n)).toContainText("current", { timeout: 1_000 });
  }).toPass({ timeout: PIPELINE_TIMEOUT, intervals: [1_000, 2_000, 3_000] });
}

test("new version replaces the old one in search; restore brings it back", async ({ page }) => {
  test.setTimeout(400_000); // three pipeline passes
  const oldWord = uniqueWord("old");
  const newWord = uniqueWord("new");
  const name = `policy-${uniqueWord()}.txt`;

  await chooseFiles(page, [text(name, `Travel policy. Approval code ${oldWord}.`)]);
  await expectUpload(page, name, { tone: "ok", text: "Ready" });
  await fileRow(page, name).getByRole("link", { name }).click();
  await page.waitForURL(/\/files\/[0-9a-f]+/); // client-side navigation: url() lags the click
  const fileUrl = page.url();

  await test.step("upload version 2 from the file page", async () => {
    const uploader = section(page, "Upload a new version");
    await chooseFiles(uploader, [text(name, `Travel policy, revised. Approval code ${newWord}.`)]);
    await expectUpload(uploader, name, { tone: "ok", text: "Ready" });
    await waitUntilCurrent(page, 2);
    await expect(versionRow(page, 1).getByRole("button", { name: "Restore" })).toBeVisible();
  });

  await test.step("search only matches the current version", async () => {
    await searchUntilFound(page, newWord, name);
    await expectNotInResults(page, oldWord, oldWord);
  });

  await test.step("restoring v1 creates v3 with v1's content", async () => {
    await page.goto(fileUrl);
    await versionRow(page, 1).getByRole("button", { name: "Restore" }).click();
    await waitUntilCurrent(page, 3);
    await searchUntilFound(page, oldWord, name);
    await expectNotInResults(page, newWord, newWord);
  });
});

test("a stale page can't silently overwrite someone else's new version", async ({ page, context }) => {
  test.setTimeout(300_000);
  const name = `budget-${uniqueWord()}.txt`;
  await chooseFiles(page, [text(name, `Budget draft ${uniqueWord()}.`)]);
  await expectUpload(page, name, { tone: "ok", text: "Ready" });
  await fileRow(page, name).getByRole("link", { name }).click();
  await page.waitForURL(/\/files\/[0-9a-f]+/);

  // Two tabs open on version 1.
  const stale = await context.newPage();
  await stale.goto(page.url());
  const uploader = (p: Page) => section(p, "Upload a new version");

  await chooseFiles(uploader(page), [text(name, `Budget v2 ${uniqueWord()}.`)]);
  await expectUpload(uploader(page), name, { tone: "ok", text: "Ready" });

  // The second tab still thinks version 1 is the latest: the API answers
  // 409 (If-Match) and the widget asks instead of overwriting.
  await chooseFiles(uploader(stale), [text(name, `Budget, other edit ${uniqueWord()}.`)]);
  const row = await expectUpload(uploader(stale), name, { tone: "error", text: "file changed" });
  await expect(row.getByRole("link", { name: "See latest" })).toBeVisible();

  await row.getByRole("button", { name: "Upload anyway" }).click();
  await expectUpload(uploader(stale), name, { tone: "ok", text: "Ready" });
  await waitUntilCurrent(stale, 3);
});
