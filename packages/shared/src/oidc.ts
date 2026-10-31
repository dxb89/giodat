// OIDC access-token refresh (refresh_token grant), framework-free so it can be
// unit-tested; apps/*/auth.ts call it from the Auth.js jwt callback.

export type Refreshed = { accessToken: string; expiresAt: number; refreshToken: string };

export class RefreshError extends Error {
  /** permanent: the IdP rejected the refresh token (revoked, expired, reused); retrying won't help */
  constructor(message: string, readonly permanent: boolean) {
    super(message);
    this.name = "RefreshError";
  }
}

export type RefresherOptions = {
  issuer: string;
  clientId: string;
  clientSecret?: string;
  fetch?: typeof fetch;
  now?: () => number; // ms
  /** keep a finished refresh this long for callers still holding the old token */
  reuseMs?: number;
  timeoutMs?: number;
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
  const inflight = new Map<string, { result: Promise<Refreshed>; until: number }>();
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
      throw new RefreshError(`refresh failed: HTTP ${res.status} ${String(body.error ?? "")}`.trim(), res.status < 500);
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
