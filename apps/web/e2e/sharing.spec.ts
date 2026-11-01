import {
  chooseFiles, downloadsTextInline, expect, expectNoResults, expectUpload, fileRow, newUser, searchUntilFound, section, signIn,
  signedInPage, test, text, uniqueWord,
} from "./fixtures";

// Two people in one organisation, each in their own browser context.
test("share with a colleague, who can find and read it, until access is removed", async ({ browser, browserName }) => {
  const alice = newUser("Alice E2E");
  const bob = newUser("Bob E2E", alice.tenantId);
  const word = uniqueWord();
  const name = `roadmap-${word}.txt`;

  // Bob signs in first: sharing by email needs an existing account.
  const bobPage = await signedInPage(browser, bob);
  const alicePage = await browser.newContext().then((c) => c.newPage());
  await signIn(alicePage, alice);

  await test.step("alice uploads and shares as viewer", async () => {
    await chooseFiles(alicePage, [text(name, `Roadmap for ${word}: ship search filters in Q1.`)]);
    await expectUpload(alicePage, name, { tone: "ok", text: "Ready" });
    await fileRow(alicePage, name).getByRole("link", { name }).click();
    const sharing = section(alicePage, "Sharing");
    await sharing.getByLabel("Email").fill(bob.email);
    await sharing.getByLabel("Access").selectOption("viewer");
    await sharing.getByRole("button", { name: "Share" }).click();
    await expect(sharing.locator(".share-list")).toContainText("Bob E2E");
    await expect(sharing.locator(".share-list")).toContainText("can view");
  });

  await test.step("bob sees it under Shared with me, in search, and can download it", async () => {
    await bobPage.goto("/shared");
    await expect(fileRow(bobPage, name)).toContainText(alice.userId);
    const result = await searchUntilFound(bobPage, word, name);
    await expect(result).toContainText("shared by");

    await result.locator(".result-title").click();
    await expect(bobPage.getByText("your access: viewer")).toBeVisible();
    // viewers can't upload versions, manage sharing or delete
    await expect(bobPage.getByText("Upload a new version")).toHaveCount(0);
    await expect(bobPage.getByRole("heading", { name: "Sharing" })).toHaveCount(0);
    await expect(bobPage.getByRole("button", { name: "Delete file" })).toHaveCount(0);
    if (!downloadsTextInline(browserName)) {
      const downloading = bobPage.waitForEvent("download");
      await bobPage.locator(".page-header").getByRole("button", { name: "Download" }).click();
      expect((await downloading).suggestedFilename()).toBe(name);
    }
  });

  await test.step("after alice removes access, bob can't find or open it", async () => {
    const fileUrl = bobPage.url();
    await alicePage.locator(".share-list li").filter({ hasText: "Bob E2E" }).getByRole("button", { name: "Remove" }).click();
    await expect(alicePage.locator(".share-list")).toContainText("Only you have access.");

    await bobPage.goto("/shared");
    await expect(fileRow(bobPage, name)).toHaveCount(0);
    await expectNoResults(bobPage, word);
    await bobPage.goto(fileUrl);
    await expect(bobPage.locator(".notice.error")).toBeVisible(); // 404: not "forbidden", it just isn't there
  });
});

test("people in another organisation can't be shared with", async ({ page }) => {
  const outsider = newUser("Mallory E2E"); // different tenant
  const outsiderPage = await signedInPage(page.context().browser()!, outsider);
  await outsiderPage.close();

  const name = `secret-${uniqueWord()}.txt`;
  await chooseFiles(page, [text(name, "Internal only.")]);
  await expectUpload(page, name, { tone: "ok", text: "Ready" });
  await fileRow(page, name).getByRole("link", { name }).click();
  const sharing = section(page, "Sharing");
  await sharing.getByLabel("Email").fill(outsider.email);
  await sharing.getByRole("button", { name: "Share" }).click();
  await expect(sharing.locator(".error")).toBeVisible();
  await expect(sharing.locator(".share-list")).toContainText("Only you have access.");
});
