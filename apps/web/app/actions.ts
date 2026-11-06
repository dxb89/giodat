"use server";

import { revalidatePath } from "next/cache";
import { redirect } from "next/navigation";

import { signIn, signOut } from "@/auth";
import { api, apiForUploads } from "@/lib/api";
import { safeNextPath, text } from "@giodat/shared/format";
import { ApiError } from "@giodat/shared/http";
import type { AskResponse } from "@giodat/shared/types";
import type { ActionResult, FileBody, InitMeta } from "@giodat/shared/upload";

// Server actions run on the Next.js server with the user's token; the
// browser never sees it. Upload actions return ActionResult (not throw)
// because Next.js redacts error details sent to the browser in production.

async function result<T>(fn: () => Promise<T>): Promise<ActionResult<T>> {
  try {
    return { ok: true, data: await fn() };
  } catch (err) {
    if (err instanceof ApiError) return { ok: false, status: err.status, code: err.code, message: err.message };
    throw err; // redirects (expired session) and bugs
  }
}

const enc = encodeURIComponent;

// ---------------------------------------------------------------- session
export async function ssoLogin(formData: FormData): Promise<void> {
  await signIn("oidc", { redirectTo: safeNextPath(formData.get("next")) });
}

export async function devLogin(formData: FormData): Promise<void> {
  await signIn("dev", {
    user_id: formData.get("user_id"),
    tenant_id: formData.get("tenant_id"),
    email: formData.get("email"),
    name: formData.get("name"),
    redirectTo: safeNextPath(formData.get("next")),
  });
}

export async function logout(): Promise<void> {
  await signOut({ redirectTo: "/login" });
}

// ---------------------------------------------------------------- uploads (used by the upload queue)
export async function initUpload(meta: InitMeta, idempotencyKey: string) {
  return result(() => apiForUploads<FileBody>("/v1/uploads", {
    method: "POST", body: meta, headers: { "Idempotency-Key": idempotencyKey },
  }));
}

export async function newVersion(fileId: string, meta: InitMeta, idempotencyKey: string, ifMatch?: number) {
  const headers: Record<string, string> = { "Idempotency-Key": idempotencyKey };
  if (ifMatch !== undefined) headers["If-Match"] = String(ifMatch);
  return result(() => apiForUploads<FileBody>(`/v1/files/${enc(fileId)}/versions`, { method: "POST", body: meta, headers }));
}

export async function uploadStatus(fileId: string) {
  return result(() => apiForUploads<FileBody>(`/v1/uploads/${enc(fileId)}`));
}

export async function batchStatus(ids: string[]) {
  return result(() => apiForUploads<{ files: FileBody[]; missing: string[] }>("/v1/uploads", {
    query: { ids: ids.join(",") },
  }));
}

export async function completeUpload(fileId: string) {
  return result(() => apiForUploads<FileBody>(`/v1/uploads/${enc(fileId)}/complete`, { method: "POST" }));
}

export async function cancelUpload(fileId: string) {
  return result(() => apiForUploads<unknown>(`/v1/uploads/${enc(fileId)}/cancel`, { method: "POST" }));
}

export async function storageLimits() {
  return result(async () => {
    const me = await apiForUploads<{ tenant: { quota_bytes: number; used_bytes: number } }>("/v1/me");
    return { remainingBytes: Math.max(0, me.tenant.quota_bytes - me.tenant.used_bytes) };
  });
}

// ---------------------------------------------------------------- files
export async function downloadUrl(fileId: string, version?: number) {
  return result(() => api<{ url: string; filename: string }>(`/v1/files/${enc(fileId)}/download`, {
    query: { version },
  }));
}

export async function deleteFile(fileId: string): Promise<void> {
  await api(`/v1/files/${enc(fileId)}`, { method: "DELETE" });
  revalidatePath("/files");
  redirect("/files");
}

export async function restoreVersion(fileId: string, version: number): Promise<void> {
  await api(`/v1/files/${enc(fileId)}/versions/${enc(String(version))}/restore`, { method: "POST" });
  revalidatePath(`/files/${fileId}`);
}

export async function deleteVersion(fileId: string, version: number): Promise<void> {
  await api(`/v1/files/${enc(fileId)}/versions/${enc(String(version))}`, { method: "DELETE" });
  revalidatePath(`/files/${fileId}`);
}

// ---------------------------------------------------------------- sharing
export type FormState = { ok: boolean; message: string } | null;

export async function shareFile(_prev: FormState, formData: FormData): Promise<FormState> {
  const fileId = text(formData.get("file_id"));
  const email = text(formData.get("email")).trim();
  const role = formData.get("role") === "editor" ? "editor" : "viewer";
  if (!email) return { ok: false, message: "Enter an email address." };
  const r = await result(() => api<{ result: string }>(`/v1/files/${enc(fileId)}/shares`, {
    method: "POST", body: { email, role },
  }));
  if (!r.ok) return { ok: false, message: r.message };
  revalidatePath(`/files/${fileId}`);
  const verb = r.data.result === "updated" ? "Updated access for" : r.data.result === "unchanged" ? "Already shared with" : "Shared with";
  return { ok: true, message: `${verb} ${email}.` };
}

export async function revokeShare(fileId: string, userId: string): Promise<void> {
  await api(`/v1/files/${enc(fileId)}/shares/${enc(userId)}`, { method: "DELETE" });
  revalidatePath(`/files/${fileId}`);
}

// ---------------------------------------------------------------- ask
// The LLM can take a while: wait longer than the API's own budget (LLM_TIMEOUT_S), so a slow answer arrives as the
// answer or the API's 503, never as a timeout here. A local model needs more (docker-compose.ollama.yml sets it).
const askTimeoutEnv = Number(process.env.ASK_TIMEOUT_MS);   // strict: "120s" is NaN, not 120 ms
const ASK_TIMEOUT_MS = Number.isInteger(askTimeoutEnv) && askTimeoutEnv > 0 ? askTimeoutEnv : 45_000;

export async function askQuestion(question: string, filters: { types?: string; scope?: string }) {
  return result(() => api<AskResponse>("/v1/ask", {
    method: "POST", body: { question, types: filters.types || undefined, scope: filters.scope || "all" },
    timeoutMs: ASK_TIMEOUT_MS,
  }));
}
