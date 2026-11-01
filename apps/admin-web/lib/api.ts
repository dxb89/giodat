// Server-side API access for server components and server actions. Never
// import this from a client component (`server-only` makes that a build error).
import "server-only";

import { headers } from "next/headers";
import { redirect } from "next/navigation";

import { auth } from "@/auth";

import { usableToken } from "@searchsvc/shared/auth";
import { ApiError, forwardedClientIp, request, type RequestOptions } from "@searchsvc/shared/http";

const API_URL = process.env.API_URL ?? "http://localhost:8001";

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

async function signInAgain(): Promise<never> {
  const here = (await headers()).get("x-pathname") ?? "/"; // set by middleware.ts
  redirect(`/login?expired=1&next=${encodeURIComponent(here)}`);
}

export async function api<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  const token = usableToken(await auth());
  if (!token) return signInAgain();
  try {
    return await request<T>(API_URL, token, path, await withClientIp(opts));
  } catch (err) {
    if (err instanceof ApiError && err.isAuth) return signInAgain();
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
