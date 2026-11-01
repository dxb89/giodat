"use server";

import { revalidatePath } from "next/cache";

import { signIn, signOut } from "@/auth";
import { api } from "@/lib/api";
import { gbToBytes, safeNextPath } from "@searchsvc/shared/format";
import { ApiError } from "@searchsvc/shared/http";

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
    roles: formData.getAll("roles").join(","),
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
  const userId = String(formData.get("user_id") ?? "");
  const confirm = String(formData.get("confirm") ?? "");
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
  const tenantId = String(formData.get("tenant_id") ?? "");
  const changes: Record<string, unknown> = {};
  const quota = String(formData.get("quota_gb") ?? "").trim();
  if (quota) {
    const bytes = gbToBytes(quota);
    if (bytes === null) return { ok: false, message: "Quota must be a positive number of GB." };
    changes.quota_bytes = bytes;
  }
  const plan = String(formData.get("plan") ?? "").trim();
  if (plan) changes.plan = plan;
  const name = String(formData.get("name") ?? "").trim();
  if (name) changes.name = name;
  const mult = String(formData.get("rate_multiplier") ?? "").trim();
  if (mult) changes.rate_multiplier = Number(mult);
  const keep = String(formData.get("keep_versions") ?? "").trim();
  if (keep) changes.keep_versions = Number(keep);
  if (Object.keys(changes).length === 0) return { ok: false, message: "Nothing to change." };
  return run(
    () => api(`/v1/platform/tenants/${encodeURIComponent(tenantId)}`, { method: "PATCH", body: changes }),
    "Saved.",
    `/platform/${tenantId}`,
  );
}
