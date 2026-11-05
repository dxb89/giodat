import {
  STORAGE_ORIGIN, chooseFiles, expect, expectUpload, fileRow, test, text, uniqueWord, uploadRow,
} from "./fixtures";

// What users see when an upload goes wrong, and that the engine recovers
// from the failures it should recover from.

test("a renamed file is rejected by the server with a readable reason", async ({ page }) => {
  // Client-side checks only look at the extension, so this reaches the
  // pipeline, which sniffs the content (reason_code: type_mismatch).
  const name = `report-${uniqueWord()}.pdf`;
  await chooseFiles(page, [{ name, mimeType: "application/pdf", body: "plain text pretending to be a PDF" }]);
  await expectUpload(page, name, { tone: "error", text: "contents don't match its type" });
  await page.reload();
  await expect(fileRow(page, name)).toContainText(/rejected|match/i);
});

test("malware is blocked", async ({ page }) => {
  // The EICAR test string, assembled at runtime so antivirus on the machine
  // running the tests doesn't quarantine this source file.
  const eicar = ["X5O!P%@AP[4\\PZX54(P^)7CC)7}$", "EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"].join("");
  const name = `invoice-${uniqueWord()}.txt`;
  await chooseFiles(page, [text(name, eicar)]);
  await expectUpload(page, name, { tone: "error", text: "contains malware" });
  // the server-rendered list catches up without a reload (it was refreshed while
  // the file was processing, and must be again once it's blocked)
  await expect(fileRow(page, name)).toContainText("contains malware");
});

test("unsupported types are refused in the browser, before anything is sent", async ({ page }) => {
  // Count requests that carry the file (the init action's body names it; so would an
  // upload to storage). Not every POST: the widget's on-mount quota lookup is one too,
  // and when it fires depends on the browser.
  let initCalls = 0;
  page.on("request", (r) => {
    if (r.method() === "POST" && (r.postData() ?? "").includes("setup.exe")) initCalls++;
  });
  await chooseFiles(page, [{ name: "setup.exe", mimeType: "application/octet-stream", body: "MZ…" }]);
  await expect(uploadRow(page, "setup.exe")).toContainText("This file type isn't supported");
  expect(initCalls, "no server action should run for a refused file").toBe(0);
});

test("uploading the same file again is reported as a duplicate; a renamed copy is a new file", async ({ page }) => {
  // GLOSSARY "Duplicate": the same name and the same contents
  const word = uniqueWord();
  const body = `Quarterly numbers ${word}.`;
  const name = `q3-${word}.txt`;
  await chooseFiles(page, [text(name, body)]);
  await expectUpload(page, name, { tone: "ok", text: "Ready" });

  await page.reload();
  await chooseFiles(page, [text(name, body)]);
  const row = await expectUpload(page, name, { tone: "muted", text: "Already uploaded" });
  // the row links to the file that already exists
  await expect(row.getByRole("link")).toHaveAttribute("href", /\/files\/[0-9a-f]{32}/);
  await page.reload();
  await expect(fileRow(page, word)).toHaveCount(1);

  const copy = `q3-signed-${word}.txt`;
  await chooseFiles(page, [text(copy, body)]);
  await expectUpload(page, copy, { tone: "ok", text: "Ready" });
  await page.reload();
  await expect(fileRow(page, word)).toHaveCount(2);
});

test("a transient storage error is retried and the upload still succeeds", async ({ page }) => {
  const name = `flaky-${uniqueWord()}.txt`;
  let attempts = 0;
  await page.route(`${STORAGE_ORIGIN}/**`, async (route) => {
    if (route.request().method() === "OPTIONS") return route.continue(); // CORS preflight
    attempts++;
    if (attempts === 1) return route.fulfill({ status: 503, body: "SlowDown" });
    return route.continue();
  });
  await chooseFiles(page, [text(name, "this upload fails once, then works")]);
  await expectUpload(page, name, { tone: "ok", text: "Ready" });
  expect(attempts).toBeGreaterThanOrEqual(2);
});

test("canceling an upload in flight removes the file", async ({ page }) => {
  const name = `cancel-me-${uniqueWord()}.txt`;
  // Hold the transfer to storage so there's time to cancel it.
  let release!: () => void;
  const held = new Promise<void>((resolve) => (release = resolve));
  await page.route(`${STORAGE_ORIGIN}/**`, async (route) => {
    if (route.request().method() === "OPTIONS") return route.continue();
    await held;
    await route.abort().catch(() => {}); // the browser already gave up on it
  });

  await chooseFiles(page, [text(name, "this never finishes uploading")]);
  const row = uploadRow(page, name);
  await expect(row).toContainText("Uploading");
  // The cancel makes the widget refresh the server-rendered list (an RSC request).
  // Reloading while it's in flight makes Next.js fall back to a full navigation,
  // which aborts our reload in Firefox, so wait for it.
  const refreshed = page.waitForResponse((r) => r.request().headers()["rsc"] === "1");
  await row.getByRole("button", { name: "Cancel" }).click();
  await expect(row).toContainText("Canceled");
  await refreshed;
  release();

  // The server dropped the pending file too (not just the browser).
  await page.reload();
  await expect(fileRow(page, name)).toHaveCount(0);
});
