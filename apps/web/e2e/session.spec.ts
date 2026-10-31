import {
  STORAGE_ORIGIN, chooseFiles, expect, expectUpload, submitDevLogin, test, text, uniqueWord, uploadRow,
} from "./fixtures";

// The login expiring in the middle of an upload must not lose the upload:
// the page stays put, uploads pause, and signing in again in a popup resumes them.
test("login expiring mid-upload pauses it; signing in again in a popup resumes it", async ({ page, context, user }) => {
  const name = `long-upload-${uniqueWord()}.txt`;

  // Hold the transfer so the login can run out while bytes are in flight.
  let release!: () => void;
  const held = new Promise<void>((resolve) => (release = resolve));
  await page.route(`${STORAGE_ORIGIN}/**`, async (route) => {
    if (route.request().method() !== "OPTIONS") await held;
    await route.continue();
  });

  await chooseFiles(page, [text(name, "uploaded across a re-login")]);
  const row = uploadRow(page, name);
  await expect(row).toContainText("Uploading");

  await context.clearCookies(); // the session is gone
  release(); // bytes reach storage (presigned URL still valid); "complete" needs the API → session_expired

  await expect(row).toContainText("Paused");
  await expect(page).toHaveURL(/\/files$/); // never navigated to /login
  const banner = page.getByRole("alert").filter({ hasText: "Your session expired" });
  await expect(banner).toContainText("1 upload is paused");

  const popupOpened = page.waitForEvent("popup");
  await banner.getByRole("button", { name: "Sign in again" }).click();
  const popup = await popupOpened;
  await submitDevLogin(popup, user);
  await popup.waitForEvent("close"); // /signed-in tells this page, then closes itself

  await expect(banner).toHaveCount(0);
  await expectUpload(page, name, { tone: "ok", text: "Ready" });
});
