// Framework-free HTTP core for the searchsvc API (unit-tested in http.test.ts).
// lib/api.ts wraps it with the session token and Next.js redirects.

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly code: string,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }

  get isAuth(): boolean {
    return this.status === 401;
  }

  get isForbidden(): boolean {
    return this.status === 403;
  }
}

export type Query = Record<string, string | number | boolean | null | undefined>;

export function buildUrl(base: string, path: string, query?: Query): string {
  if (!path.startsWith("/")) throw new Error(`path must start with '/': ${path}`);
  // An id from the browser (server-action argument, route param) must never climb to another
  // route: the URL parser resolves "..", "%2e%2e" and mixes of both, so refuse such segments.
  if (path.split(/[?#]/, 1)[0].split("/").some((s) => /^(\.|%2e){1,2}$/i.test(s))) {
    throw new Error(`path must not contain dot segments: ${path}`);
  }
  const url = new URL(base.replace(/\/+$/, "") + path);
  for (const [k, v] of Object.entries(query ?? {})) {
    if (v !== undefined && v !== null && v !== "") url.searchParams.set(k, String(v));
  }
  return url.toString();
}

export type RequestOptions = {
  method?: "GET" | "POST" | "PATCH" | "DELETE";
  query?: Query;
  body?: unknown;
  timeoutMs?: number;
  requestId?: string;
  headers?: Record<string, string>; // e.g. Idempotency-Key, If-Match
};

export async function request<T>(
  base: string,
  token: string,
  path: string,
  opts: RequestOptions = {},
  fetchImpl: typeof fetch = fetch,
): Promise<T> {
  const headers: Record<string, string> = {
    ...(opts.headers ?? {}),
    Authorization: `Bearer ${token}`, // never overridable by callers
    Accept: "application/json",
  };
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  if (opts.requestId) headers["X-Request-Id"] = opts.requestId;

  let res: Response;
  try {
    res = await fetchImpl(buildUrl(base, path, opts.query), {
      method: opts.method ?? "GET",
      headers,
      body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
      cache: "no-store",
      signal: AbortSignal.timeout(opts.timeoutMs ?? 10_000),
    });
  } catch (err) {
    throw new ApiError(503, "unreachable", `API unreachable: ${(err as Error).message}`);
  }

  const text = await res.text();
  let data: unknown = undefined;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = undefined;
    }
  }
  if (!res.ok) {
    const body = (data ?? {}) as { error?: string; message?: string };
    throw new ApiError(res.status, body.error ?? "http_error", body.message ?? `HTTP ${res.status}`);
  }
  return data as T;
}

/** The client address a Next server should pass on to the API: the *last*
 *  X-Forwarded-For hop, the one the proxy in front of it added. Anything
 *  earlier (and X-Real-IP) arrives from the browser and can be forged; Next.js
 *  keeps a browser-sent X-Forwarded-For as is. So the web apps must sit behind
 *  a proxy that sets or appends it (deploy/edge-nginx.conf). */
export function forwardedClientIp(xForwardedFor: string | null | undefined): string | null {
  const last = (xForwardedFor ?? "").split(",").pop()?.trim() ?? "";
  return last && last.length <= 45 ? last : null; // 45: longest textual IPv6 address
}
