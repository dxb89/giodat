import { readFile } from "node:fs/promises";

import {
  acceptNextDialog, chooseFiles, downloadsTextInline, expect, expectNoResults, expectUpload, fileRow, searchUntilFound, test, text,
  uniqueWord,
} from "./fixtures";

// The main path through the product, in one user's session:
// upload → processed → listed → searchable → downloadable → answerable → deleted.
test("upload, wait until ready, search, download, ask, delete", async ({ page, browserName }) => {
  const word = uniqueWord();
  const name = `launch-plan-${word}.txt`;
  const body = [
    "Project overview.",
    `The launch codename is ${word}.`,
    "The budget review happens every Tuesday.",
  ].join("\n");

  await test.step("upload and wait until it's ready", async () => {
    await chooseFiles(page, [text(name, body)]);
    await expectUpload(page, name, { tone: "ok", text: "Ready" });
    // The list re-renders on the server once the queue settles.
    await expect(fileRow(page, name)).toContainText("Ready");
  });

  await test.step("search finds it with the match highlighted", async () => {
    const result = await searchUntilFound(page, word, name);
    await expect(result.locator(".snippet mark")).toHaveText(new RegExp(word, "i"));
    await result.locator(".result-title").click();
    await expect(page.getByRole("heading", { level: 1 })).toContainText(name);
    await expect(page.locator("h1 .badge")).toHaveText("Ready");
  });

  await test.step("download returns the original bytes as an attachment", async () => {
    if (downloadsTextInline(browserName)) return;
    const downloading = page.waitForEvent("download");
    await page.locator(".page-header").getByRole("button", { name: "Download" }).click();
    const download = await downloading;
    expect(new URL(download.url()).origin, "downloads come from the separate download origin")
      .not.toBe(new URL(page.url()).origin);
    expect(download.suggestedFilename()).toBe(name);
    expect(await readFile(await download.path(), "utf8")).toBe(body);
  });

  await test.step("ask answers from the document and cites it", async () => {
    await page.goto("/ask");
    await page.getByLabel("Question").fill("What is the launch codename?");
    await page.getByRole("button", { name: "Ask" }).click();
    const answer = page.locator(".answer");
    await expect(answer).toBeVisible({ timeout: 45_000 });
    // Grounded: the answer cites the document, whoever wrote it.
    await expect(answer.locator(".sources").getByRole("link", { name })).toBeVisible();
    // Quoted passages (the extractive backend, or a degraded answer) carry the exact words; a real model may
    // paraphrase a random token ("zebub" for "zebub12bafd6"), so only the citation proves its answer.
    const quoted = (await answer.getByText(/Answered by extractive|most relevant passages/).count()) > 0;
    if (quoted) await expect(answer.locator(".answer-text")).toContainText(word);

    await answer.locator(".answer-text a.cite").first().click();
    await expect(page).toHaveURL(/\/files\/[0-9a-f]{32}/);
    await expect(page.getByRole("heading", { level: 1 })).toContainText(name);
  });

  await test.step("delete removes it from the list and from search", async () => {
    acceptNextDialog(page);
    await page.getByRole("button", { name: "Delete file" }).click();
    await expect(page).toHaveURL(/\/files$/);
    await expect(fileRow(page, name)).toHaveCount(0);
    await expectNoResults(page, word);
  });
});

test("several files at once: each gets its own row and all become searchable", async ({ page }) => {
  const word = uniqueWord();
  const files = [
    text(`a-${word}.txt`, `Alpha notes mention ${word} once.`),
    { name: `b-${word}.md`, mimeType: "text/markdown", body: `# Beta\n\nThe ${word} rollout plan.` },
    text(`c-${word}.txt`, `Gamma: ${word} appears here too.`),
  ];
  await chooseFiles(page, files);
  for (const f of files) await expectUpload(page, f.name, { tone: "ok", text: "Ready" });

  await expect(async () => {
    await page.goto(`/search?q=${word}`);
    await expect(page.locator(".results li")).toHaveCount(files.length, { timeout: 1_000 });
  }).toPass({ timeout: 30_000 });
  // the type facet counts what's in the results
  await expect(page.locator(".facet").filter({ hasText: "Type" })).toContainText("markdown");
});
