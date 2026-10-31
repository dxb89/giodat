// Server-side API access for server components and server actions. Never
// import this from a client component (`server-only` makes that a build error).
import "server-only";

import { headers } from "next/headers";
import { redirect } from "next/navigation";

import { auth } from "@/auth";

import { ApiError, request, type RequestOptions } from "@searchsvc/shared/http";

const API_URL = process.env.API_URL ?? "http://localhost:8001";

/** Pass the browser's address on to the API, which limits requests per client
 *  IP before checking tokens. Without it every user would share this server's
 *  address (one user's expired tokens could lock everyone out). The API only
 *  believes it when this server is in its TRUSTED_PROXIES. */
async function withClientIp(opts: RequestOptions): Promise<RequestOptions> {
  const h = await headers();
  const forwarded = h.get("x-forwarded-for") ?? h.get("x-real-ip");
  if (!forwarded) return opts;
  return { ...opts, headers: { ...opts.headers, "X-Forwarded-For": forwarded.slice(0, 512) } };
}

export async function api<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  const session = await auth();
  const token = session?.accessToken;
  if (!token || (session.expiresAt && session.expiresAt * 1000 < Date.now())) {
    redirect("/login?expired=1");
  }
  try {
    return await request<T>(API_URL, token, path, await withClientIp(opts));
  } catch (err) {
    if (err instanceof ApiError && err.isAuth) redirect("/login?expired=1");
    throw err;
  }
}

/** Like api(), but returns the ApiError instead of throwing (for pages that render it). */
export async function tryApi<T>(path: string, opts: RequestOptions = {}): Promise<T | ApiError> {
  try {
    return await api<T>(path, opts);
  } catch (err) {
    if (err instanceof ApiError) return err;
    throw err; // includes Next.js redirect signals
  }
}
