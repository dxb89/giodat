// Server-side API access for server components and server actions. Never
// import this from a client component (`server-only` makes that a build error).
import "server-only";

import { headers } from "next/headers";
import { redirect } from "next/navigation";

import { auth } from "@/auth";

import { ApiError, forwardedClientIp, request, type RequestOptions } from "@searchsvc/shared/http";
import { SESSION_EXPIRED } from "@searchsvc/shared/upload";

const API_URL = process.env.API_URL ?? "http://localhost:8000";

async function currentToken(): Promise<string | null> {
  const session = await auth();
  const token = session?.accessToken;
  if (!token || (session.expiresAt && session.expiresAt * 1000 < Date.now())) return null;
  return token;
}

/** Pass the browser's address on to the API, which limits requests per client
 *  IP before checking tokens. Without it every user would share this server's
 *  address (one user's expired tokens could lock everyone out). The API only
 *  believes it when this server is in its TRUSTED_PROXIES, and it's only right
 *  when a proxy in front of this server sets X-Forwarded-For (see forwardedClientIp). */
async function withClientIp(opts: RequestOptions): Promise<RequestOptions> {
  const ip = forwardedClientIp((await headers()).get("x-forwarded-for"));
  if (!ip) return opts;
  return { ...opts, headers: { ...opts.headers, "X-Forwarded-For": ip } };
}

export async function api<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  const token = await currentToken();
  if (!token) redirect("/login?expired=1");
  try {
    return await request<T>(API_URL, token, path, await withClientIp(opts));
  } catch (err) {
    if (err instanceof ApiError && err.isAuth) redirect("/login?expired=1");
    throw err;
  }
}

/** For server actions the upload queue calls. An expired login is reported as
 *  an ApiError (401 session_expired) instead of a redirect: a redirect from a
 *  server action navigates the page away and kills every upload in progress.
 *  The queue pauses instead and resumes after the user signs in again. */
export async function apiForUploads<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  const token = await currentToken();
  if (!token) throw new ApiError(401, SESSION_EXPIRED, "Your session expired. Sign in again to continue.");
  return request<T>(API_URL, token, path, await withClientIp(opts)); // an API 401 surfaces as ApiError(401) too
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
