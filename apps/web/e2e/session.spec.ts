import type { Request } from "@playwright/test";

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

  // Auth.js renews the session cookie on every response, Next's prefetches included: a response still on its way when
  // the cookies are cleared puts the session back (the cause of this test's rare failures). So the login expires only
  // with nothing on the wire: new requests wait at a gate, the ones already sent finish (their renewals land first),
  // then the cookies go and the gate opens (requests sent after carry none: Chromium attaches cookies on sending).
  // One response is held on purpose so the race happens on every run.
  const app = new URL(page.url()).origin;
  const onTheWire = new Set<Request>();
  page.on("requestfinished", (r) => onTheWire.delete(r));
  page.on("requestfailed", (r) => onTheWire.delete(r));
  let gate: Promise<void> | undefined;
  let releaseLate!: () => void;
  const late = new Promise<void>((resolve) => (releaseLate = resolve));
  let lateAnswered!: () => void;
  const answered = new Promise<void>((resolve) => (lateAnswered = resolve));
  await page.route(`${app}/**`, async (route) => {
    if (gate) await gate;
    onTheWire.add(route.request());
    if (route.request().headers()["x-late"] !== "1") return route.continue();
    const response = await route.fetch(); // answered with the session it carried ...
    lateAnswered();
    await late;
    await route.fulfill({ response }); // ... but delivered later: its renewed session cookie arrives late
  });
  const expireLogin = async (): Promise<void> => {
    let open!: () => void;
    gate = new Promise<void>((resolve) => (open = resolve));
    releaseLate();
    await expect.poll(() => onTheWire.size, { timeout: 15_000 }).toBe(0); // every renewal has landed
    await context.clearCookies(); // the session is gone, and nothing on its way can bring it back
    gate = undefined;
    open();
  };

  await chooseFiles(page, [text(name, "uploaded across a re-login")]);
  const row = uploadRow(page, name);
  await expect(row).toContainText("Uploading");

  // a request on its way as the login runs out (as a prefetch would be)
  await page.evaluate(() => { void fetch(location.pathname, { headers: { RSC: "1", "x-late": "1" } }).then((r) => r.text()); });
  await answered;
  await expireLogin();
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
