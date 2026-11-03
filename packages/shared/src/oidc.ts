// OIDC access-token refresh (refresh_token grant), framework-free so it can be
// unit-tested; apps/*/auth.ts call it from the Auth.js jwt callback.
import { type Env, uiClaims } from "./auth.ts";
import { text } from "./format.ts";

export type Refreshed = { accessToken: string; expiresAt: number; refreshToken: string };

export class RefreshError extends Error {
  /** permanent: the IdP rejected the refresh token (revoked, expired, reused); retrying won't help */
  constructor(message: string, readonly permanent: boolean) {
    super(message);
    this.name = "RefreshError";
  }
}

type InflightEntry = { result: Promise<Refreshed>; until: number };
type Inflight = Map<string, InflightEntry>;

export type RefresherOptions = {
  issuer: string;
  clientId: string;
  clientSecret?: string;
  fetch?: typeof fetch;
  now?: () => number; // ms
  /** keep a finished refresh this long for callers still holding the old token */
  reuseMs?: number;
  timeoutMs?: number;
  /** refreshes in flight or just done, shared with other refreshers (default: this one's own) */
  inflight?: Inflight;
};

/**
 * Returns `refresh(refreshToken)`. Concurrent and repeated calls with the same
 * refresh token share one request: in one HTTP request the jwt callback runs
 * in middleware and again in the page/action behind it (which still sees the
 * old cookie), and parallel uploads make several requests at once. With
 * rotating refresh tokens, presenting an old one twice can make the IdP revoke
 * the session. Per process only: run several instances with sticky sessions,
 * or share results through a store.
 */
export function createRefresher(o: RefresherOptions): (refreshToken: string) => Promise<Refreshed> {
  const doFetch = o.fetch ?? fetch;
  const now = o.now ?? Date.now;
  const reuseMs = o.reuseMs ?? 60_000;
  const timeoutMs = o.timeoutMs ?? 10_000;
  const issuer = o.issuer.replace(/\/+$/, "");
  const inflight: Inflight = o.inflight ?? new Map<string, InflightEntry>();
  let endpoint: Promise<string> | null = null;

  const tokenEndpoint = () =>
    (endpoint ??= doFetch(`${issuer}/.well-known/openid-configuration`, { signal: AbortSignal.timeout(timeoutMs) })
      .then(async (r) => {
        if (!r.ok) throw new RefreshError(`OIDC discovery failed: HTTP ${r.status}`, false);
        const { token_endpoint } = (await r.json()) as { token_endpoint?: string };
        if (!token_endpoint) throw new RefreshError("OIDC discovery: no token_endpoint", false);
        return token_endpoint;
      })
      .catch((err) => {
        endpoint = null; // try discovery again next time
        throw err instanceof RefreshError ? err : new RefreshError(`OIDC discovery failed: ${String(err)}`, false);
      }));

  async function request(refreshToken: string): Promise<Refreshed> {
    const url = await tokenEndpoint();
    const form = new URLSearchParams({ grant_type: "refresh_token", refresh_token: refreshToken, client_id: o.clientId });
    if (o.clientSecret) form.set("client_secret", o.clientSecret);
    let res: Response;
    try {
      res = await doFetch(url, {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: form,
        signal: AbortSignal.timeout(timeoutMs),
      });
    } catch (err) {
      throw new RefreshError(`token endpoint unreachable: ${String(err)}`, false);
    }
    const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
    if (!res.ok || typeof body.access_token !== "string") {
      // 4xx: the IdP rejected this refresh token, except 429 (rate limited: the token is still good)
      throw new RefreshError(`refresh failed: HTTP ${res.status} ${text(body.error)}`.trim(),
        res.status < 500 && res.status !== 429);
    }
    const expiresIn = Number(body.expires_in);
    return {
      accessToken: body.access_token,
      expiresAt: Math.floor(now() / 1000) + (Number.isFinite(expiresIn) && expiresIn > 0 ? expiresIn : 300),
      refreshToken: typeof body.refresh_token === "string" ? body.refresh_token : refreshToken,
    };
  }

  return (refreshToken: string) => {
    const t = now();
    for (const [k, v] of inflight) if (v.until <= t) inflight.delete(k); // lazy expiry, no timers
    const hit = inflight.get(refreshToken);
    if (hit) return hit.result;
    const result = request(refreshToken);
    inflight.set(refreshToken, { result, until: Number.POSITIVE_INFINITY });
    result.then(
      () => inflight.set(refreshToken, { result, until: now() + reuseMs }),
      () => inflight.delete(refreshToken), // failures aren't cached: the next caller may retry
    );
    return result;
  };
}

/** Refresh when the access token expires within `marginS` seconds. */
export function needsRefresh(expiresAt: number | undefined, nowMs: number, marginS = 60): boolean {
  return expiresAt !== undefined && nowMs >= (expiresAt - marginS) * 1000;
}

/** A refresher for the configured IdP (OIDC_ISSUER / _CLIENT_ID / _CLIENT_SECRET), or null without one. */
export function refresherFromEnv(env: Env): ((refreshToken: string) => Promise<Refreshed>) | null {
  if (!env.OIDC_ISSUER) return null;
  // Next.js loads this module once per bundle (middleware, pages, route handlers) in one
  // process. They must share in-flight refreshes, or two of them present the same rotating
  // refresh token and the IdP rejects the second (invalid_grant). Needs the middleware on
  // the Node.js runtime: the edge runtime has its own globalThis.
  const g = globalThis as typeof globalThis & { __searchsvcRefreshes?: Map<string, Inflight> };
  const all = (g.__searchsvcRefreshes ??= new Map<string, Inflight>());
  const key = `${env.OIDC_ISSUER}|${env.OIDC_CLIENT_ID ?? ""}`;
  if (!all.has(key)) all.set(key, new Map());
  return createRefresher({ issuer: env.OIDC_ISSUER, clientId: env.OIDC_CLIENT_ID ?? "",
    clientSecret: env.OIDC_CLIENT_SECRET, inflight: all.get(key) });
}

/** What both apps keep in the Auth.js JWT (the encrypted session cookie). */
export type SessionToken = {
  accessToken?: string;
  expiresAt?: number;
  refreshToken?: string;
  refreshError?: string;
  userId?: string;
  tenantId?: string;
  roles?: string[];
};

/** What Auth.js passes the jwt callback on sign-in (OIDC account, or the dev login's user). */
export type SignIn = {
  account?: { provider: string; access_token?: string; expires_at?: number; refresh_token?: string } | null;
  user?: { accessToken?: string; expiresAt?: number } | null;
};

/**
 * Both apps' jwt callback: capture the API token on sign-in, refresh it shortly
 * before it expires, and re-read who it's for whenever it changes (roles can
 * change at the IdP). Updates `token` in place.
 */
export async function updateSessionToken(
  token: SessionToken,
  { account, user }: SignIn,
  refresh: ((refreshToken: string) => Promise<Refreshed>) | null,
  nowMs: number = Date.now(),
): Promise<void> {
  const before = token.accessToken;
  if (account?.provider === "oidc" && account.access_token) {
    token.accessToken = account.access_token;
    token.expiresAt = account.expires_at;
    token.refreshToken = account.refresh_token;
    token.refreshError = undefined;
  } else if (user?.accessToken) {
    token.accessToken = user.accessToken; // dev login: 8 h token, no refresh
    token.expiresAt = user.expiresAt;
    token.refreshToken = undefined;
  } else if (refresh && token.refreshToken && needsRefresh(token.expiresAt, nowMs)) {
    try {
      const r = await refresh(token.refreshToken);
      token.accessToken = r.accessToken;
      token.expiresAt = r.expiresAt;
      token.refreshToken = r.refreshToken;
      token.refreshError = undefined;
    } catch (err) {
      // Keep the old token: once it expires, pages send the user to /login (the
      // upload queue pauses). Stop retrying a refresh token the IdP rejected;
      // keep it if the IdP was just unreachable.
      console.warn("access token refresh failed:", err instanceof Error ? err.message : err);
      token.refreshError = err instanceof Error ? err.message : String(err);
      if (err instanceof RefreshError && err.permanent) token.refreshToken = undefined;
    }
  }
  if (token.accessToken && (token.accessToken !== before || !token.userId)) {
    Object.assign(token, uiClaims(token.accessToken)); // for menus only: the API re-verifies everything
  }
}
