import { randomBytes } from "node:crypto";

import { expect, test, type Browser, type Page } from "@playwright/test";

// The admin console through the whole stack, with the dev login (ALLOW_DEV_LOGIN).
// Every test uses fresh users in fresh tenants.

const hex = (bytes: number) => randomBytes(bytes).toString("hex");
type User = { id: string; tenant: string };
const newUser = (tenant = `t${hex(6)}`): User => ({ id: `u${hex(6)}`, tenant });
const ROLES = ["tenant_admin", "platform_admin"];
// The same console deployed twice: tenant console = baseURL (public API), operator console here (api-internal).
const OPERATOR_URL = process.env.OPERATOR_URL ?? "http://localhost:3002";

/** Signs in through the dev login form in its own browser context (first sign-in creates the account). */
// `home`: where sign-in lands. "/" redirects by role; without a role the console accepts, it stays on "/"
// and shows "No admin access." (e.g. a platform admin on the tenant console).
async function signIn(browser: Browser, user: User, roles: string[], baseURL?: string, home?: string): Promise<Page> {
  const page = await (await browser.newContext(baseURL ? { baseURL } : {})).newPage();
  await page.goto("/login");
  await page.getByLabel("User id", { exact: true }).fill(user.id);
  await page.getByLabel("Tenant id", { exact: true }).fill(user.tenant);
  for (const role of ROLES) await page.getByRole("checkbox", { name: role }).setChecked(roles.includes(role));
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  home ??= roles.includes("tenant_admin") ? "/usage" : roles.includes("platform_admin") ? "/platform" : "/";
  await page.waitForURL((url) => url.pathname === home);
  return page;
}

/** Account and tenant changes reach each API process's identity cache within 30 s: reload until shown. */
async function eventuallyRefused(page: Page, message: string): Promise<void> {
  await expect(async () => {
    await page.reload();
    await expect(page.getByText(message)).toBeVisible({ timeout: 1_000 });
  }).toPass({ timeout: 45_000, intervals: [1_000, 2_000, 5_000] });
}

test("people without an admin role get no access", async ({ browser }) => {
  const page = await signIn(browser, newUser(), []);
  await expect(page.getByText("No admin access.")).toBeVisible();
  await expect(page.getByRole("link", { name: "Users" })).toHaveCount(0);
});

test("a tenant admin can't reach the platform pages", async ({ browser }) => {
  const page = await signIn(browser, newUser(), ["tenant_admin"]);
  await expect(page.getByRole("link", { name: "Platform" })).toHaveCount(0);
  await page.goto("/platform");
  await expect(page.getByText("No access.")).toBeVisible();
});

test("the tenant console has no platform pages, even for a platform admin", async ({ browser }) => {
  const page = await signIn(browser, newUser(), ["platform_admin"], undefined, "/");
  await expect(page.getByText("No admin access.")).toBeVisible(); // its API has no platform routes
  await expect(page.getByRole("link", { name: "Platform" })).toHaveCount(0);
});

test("a tenant admin deactivates, reactivates and purges a user; it's enforced and audited", async ({ browser }) => {
  const member = newUser();
  const memberPage = await signIn(browser, member, []); // creates the member's account
  const admin = newUser(member.tenant);
  const page = await signIn(browser, admin, ["tenant_admin"]);
  await expect(page).toHaveURL(/\/usage$/);

  await page.goto("/users");
  const row = page.locator("tbody tr").filter({ hasText: member.id });
  const pill = row.locator(".pill");
  await expect(pill).toHaveText("active");
  // admins can't act on themselves
  const self = page.locator("tbody tr").filter({ hasText: admin.id });
  await expect(self).toContainText("you");
  await expect(self.getByRole("button", { name: "Deactivate" })).toHaveCount(0);

  await test.step("deactivate: the member is refused by the API", async () => {
    await row.getByRole("button", { name: "Deactivate" }).click();
    await expect(pill).toHaveText("deactivated");
    await eventuallyRefused(memberPage, "account is deactivated");
  });

  await test.step("reactivate", async () => {
    await row.getByRole("button", { name: "Activate" }).click();
    await expect(pill).toHaveText("active");
  });

  await test.step("purge needs the user id typed exactly", async () => {
    await row.getByText("Purge…").click();
    const confirm = row.getByLabel(`Type ${member.id} to confirm`);
    await confirm.fill("not-the-id");
    await row.getByRole("button", { name: "Purge user" }).click();
    await expect(row).toContainText("Type the user id exactly to confirm.");
    await expect(pill).toHaveText("active");
    await confirm.fill(member.id);
    await row.getByRole("button", { name: "Purge user" }).click();
    await expect(pill).toHaveText("deactivated");
  });

  await test.step("every action is in the audit log", async () => {
    await page.goto("/audit");
    const log = page.locator("tbody");
    for (const action of ["admin.user_deactivated", "admin.user_active", "admin.user_purge"]) {
      await expect(log).toContainText(action);
    }
  });
});

test("a platform admin edits and suspends a tenant, and the suspension is enforced", async ({ browser }) => {
  const customer = newUser();
  const customerPage = await signIn(browser, customer, []); // creates the customer's tenant
  const page = await signIn(browser, newUser(), ["platform_admin"], OPERATOR_URL);
  await expect(page).toHaveURL(/\/platform$/);

  await page.goto(`/platform/${customer.tenant}`);
  await expect(page.getByRole("heading", { level: 1 })).toContainText(customer.tenant);
  const status = page.locator("h1 .pill");
  await expect(status).toHaveText("active");

  await test.step("settings are saved", async () => {
    await page.getByLabel("Plan").fill("pro");
    await page.getByLabel("Quota (GB)").fill("2");
    await page.getByRole("button", { name: "Save changes" }).click();
    await expect(page.getByText("Saved.")).toBeVisible();
    await page.reload();
    await expect(page.getByLabel("Plan")).toHaveValue("pro");
    await expect(page.getByLabel("Quota (GB)")).toHaveValue("2.00");
  });

  await test.step("suspend: the tenant's users are refused by the API", async () => {
    await page.getByRole("button", { name: "Suspend" }).click();
    await expect(status).toHaveText("suspended");
    await eventuallyRefused(customerPage, "organisation is suspended");
  });

  await test.step("reactivate", async () => {
    await page.getByRole("button", { name: "Reactivate" }).click();
    await expect(status).toHaveText("active");
  });
});

test("billing: a tenant admin sees their period so far; an operator links the tenant to a billing customer", async ({ browser }) => {
  const admin = newUser();
  const adminPage = await signIn(browser, admin, ["tenant_admin"]);
  await adminPage.getByRole("link", { name: "Billing", exact: true }).click();
  await expect(adminPage.getByRole("heading", { level: 1 })).toHaveText("Billing");
  await expect(adminPage.getByText("open: so far")).toBeVisible();
  await expect(adminPage.getByRole("heading", { name: "Closed periods" })).toBeVisible();

  const ops = await signIn(browser, newUser(), ["platform_admin"], OPERATOR_URL);
  await ops.goto(`/platform/${admin.tenant}`);
  const customer = `cus_${hex(4)}`;
  await ops.getByLabel("Billing customer id").fill(customer);
  await ops.getByRole("button", { name: "Save changes" }).click();
  await expect(ops.getByText("Saved.")).toBeVisible();
  await ops.getByRole("link", { name: "Billing", exact: true }).first().click();
  await expect(ops.getByRole("heading", { level: 1 })).toHaveText(`Billing · ${admin.tenant}`);
  await expect(ops.getByText(customer)).toBeVisible();

  await test.step("the overview lists the tenant (not closed yet) and downloads the period as CSV", async () => {
    const month = new Date().toISOString().slice(0, 7);
    await ops.goto(`/platform/billing?period=${month}`);
    await expect(ops.getByRole("row", { name: new RegExp(admin.tenant) })).toContainText("not closed");
    const [file] = await Promise.all([ops.waitForEvent("download"), ops.getByRole("link", { name: "Download CSV" }).click()]);
    expect(file.suggestedFilename()).toBe(`billing-${month}.csv`);
  });
});
