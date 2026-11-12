"use server";

import { revalidatePath } from "next/cache";

import { signIn, signOut } from "@/auth";
import { api } from "@/lib/api";
import { gbToBytes, safeNextPath, text } from "@giodat/shared/format";
import { ApiError } from "@giodat/shared/http";

export type ActionResult = { ok: boolean; message: string } | null;

async function run(fn: () => Promise<unknown>, okMessage: string, path: string): Promise<ActionResult> {
  try {
    await fn();
  } catch (err) {
    if (err instanceof ApiError) return { ok: false, message: err.message };
    throw err; // redirects and unexpected errors go to Next.js
  }
  revalidatePath(path);
  return { ok: true, message: okMessage };
}

// ---------------------------------------------------------------- session
export async function ssoLogin(formData: FormData): Promise<void> {
  await signIn("oidc", { redirectTo: safeNextPath(formData.get("next"), "/") });
}

export async function devLogin(formData: FormData): Promise<void> {
  await signIn("dev", {
    user_id: formData.get("user_id"),
    tenant_id: formData.get("tenant_id"),
    roles: formData.getAll("roles").map(text).join(","),
    email: formData.get("email"),
    redirectTo: safeNextPath(formData.get("next"), "/"),
  });
}

export async function logout(): Promise<void> {
  await signOut({ redirectTo: "/login" });
}

// ---------------------------------------------------------------- tenant admin
export async function setUserStatus(userId: string, status: "active" | "deactivated"): Promise<void> {
  const verb = status === "active" ? "activate" : "deactivate";
  await api(`/v1/admin/users/${encodeURIComponent(userId)}/${verb}`, { method: "POST" });
  revalidatePath("/users");
}

export async function purgeUser(_prev: ActionResult, formData: FormData): Promise<ActionResult> {
  const userId = text(formData.get("user_id"));
  const confirm = text(formData.get("confirm"));
  if (confirm !== userId) return { ok: false, message: "Type the user id exactly to confirm." };
  return run(
    () => api(`/v1/admin/users/${encodeURIComponent(userId)}/purge`, { method: "POST", body: { confirm } }),
    `${userId} was deactivated and their files are being deleted.`,
    "/users",
  );
}

// ---------------------------------------------------------------- platform
export async function setTenantStatus(tenantId: string, status: "active" | "suspended"): Promise<void> {
  const verb = status === "active" ? "activate" : "suspend";
  await api(`/v1/platform/tenants/${encodeURIComponent(tenantId)}/${verb}`, { method: "POST" });
  revalidatePath(`/platform/${tenantId}`);
  revalidatePath("/platform");
}

export async function updateTenant(_prev: ActionResult, formData: FormData): Promise<ActionResult> {
  const tenantId = text(formData.get("tenant_id"));
  const changes: Record<string, unknown> = {};
  const quota = text(formData.get("quota_gb")).trim();
  if (quota) {
    const bytes = gbToBytes(quota);
    if (bytes === null) return { ok: false, message: "Quota must be a positive number of GB." };
    changes.quota_bytes = bytes;
  }
  const plan = text(formData.get("plan")).trim();
  if (plan) changes.plan = plan;
  const name = text(formData.get("name")).trim();
  if (name) changes.name = name;
  const mult = text(formData.get("rate_multiplier")).trim();
  if (mult) changes.rate_multiplier = Number(mult);
  const keep = text(formData.get("keep_versions")).trim();
  if (keep) changes.keep_versions = Number(keep);
  if (formData.has("billing_customer_id")) changes.billing_customer_id = text(formData.get("billing_customer_id")).trim();
  if (Object.keys(changes).length === 0) return { ok: false, message: "Nothing to change." };
  return run(
    () => api(`/v1/platform/tenants/${encodeURIComponent(tenantId)}`, { method: "PATCH", body: changes }),
    "Saved.",
    `/platform/${tenantId}`,
  );
}

/** An operator's correction to a closed billing period (DESIGN_LOG 53): recorded apart with its reason, audited. */
export async function addAdjustment(_prev: ActionResult, formData: FormData): Promise<ActionResult> {
  const tenantId = text(formData.get("tenant_id"));
  const period = text(formData.get("period"));
  const body = {
    period,
    meter: text(formData.get("meter")).trim(),
    amount: text(formData.get("amount")).trim(),
    reason: text(formData.get("reason")).trim(),
  };
  if (!body.meter || !body.amount || !body.reason) return { ok: false, message: "Meter, amount and reason are needed." };
  return run(
    () => api(`/v1/platform/tenants/${encodeURIComponent(tenantId)}/billing/adjustments`, { method: "POST", body }),
    "Adjustment recorded.",
    `/platform/${tenantId}/billing?period=${encodeURIComponent(period)}`,
  );
}

