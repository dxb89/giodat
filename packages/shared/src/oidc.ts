// OIDC access-token refresh (refresh_token grant), framework-free so it can be
// unit-tested; apps/*/auth.ts call it from the Auth.js jwt callback.
import { createCipheriv, createDecipheriv, createHmac, hkdfSync, randomBytes } from "node:crypto";
import { createClient } from "@redis/client";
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
  /** shares refreshes with the app's other instances (Redis); without it, per process only (sticky sessions) */
  store?: RefreshStore;
  /** the app's own secret (AUTH_SECRET): what the store holds is encrypted and keyed with keys derived from it */
  storeSecret?: string;
  /** how often an instance waiting for another's refresh looks for the result */
  pollMs?: number;
  sleep?: (ms: number) => Promise<void>;
};

/** What the refresh cache needs from a store shared by the app's instances (Redis: `redisRefreshStore`). */
export type RefreshStore = {
  get(key: string): Promise<string | null>;
  /** holds `key` for `ttlMs` if nobody does: true, with `owner` stored as its value */
  claim(key: string, owner: string, ttlMs: number): Promise<boolean>;
  put(key: string, value: string, ttlMs: number): Promise<void>;
  /** lets go of `key` only if `owner` still holds it (it may have expired and been claimed by another since) */
  release(key: string, owner: string): Promise<void>;
};

/**
 * Returns `refresh(refreshToken)`. Concurrent and repeated calls with the same
 * refresh token share one request: in one HTTP request the jwt callback runs
 * in the proxy and again in the page/action behind it (which still sees the
 * old cookie), and parallel uploads make several requests at once. With
 * rotating refresh tokens, presenting an old one twice can make the IdP revoke
 * the session. With a `store` (Redis) the app's instances share them too: one
 * claims the refresh, the others wait for its result, so no sticky sessions are
 * needed; without one (or while it's down), per process only.
 */
export function createRefresher(o: RefresherOptions): (refreshToken: string) => Promise<Refreshed> {
  const doFetch = o.fetch ?? fetch;
  const now = o.now ?? Date.now;
  const reuseMs = o.reuseMs ?? 60_000;
  const timeoutMs = o.timeoutMs ?? 10_000;
  const issuer = o.issuer.replace(/\/+$/, "");
  const inflight: Inflight = o.inflight ?? new Map<string, InflightEntry>();
  const pollMs = o.pollMs ?? 100;
  const sleep = o.sleep ?? ((ms: number) => new Promise<void>((r) => setTimeout(r, ms)));
  const sealer = o.store && o.storeSecret ? createSealer(o.storeSecret) : null;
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

  /** The store's part: a finished refresh from any instance, else claim it, else wait for whoever has. */
  async function shared(store: RefreshStore, s: Sealer, refreshToken: string): Promise<Refreshed> {
    const id = s.key(refreshToken); // an HMAC: the store never sees the refresh token
    const holdMs = 2 * timeoutMs + 2_000; // the claimer's refresh may take discovery + the token request
    const owner = randomBytes(16).toString("base64url");
    const deadline = now() + holdMs;
    for (;;) {
      const done = await tryStore(() => store.get(`done:${id}`));
      const opened = done ? s.open(id, done) : null;
      if (opened) return opened;
      // held past the reuse window: if the result can't be stored, a later caller with the old token must not present it
      const claimed = await tryStore(() => store.claim(`lock:${id}`, owner, holdMs + reuseMs));
      if (claimed !== false) { // ours, or the store is down: refresh here
        let r: Refreshed;
        try {
          r = await request(refreshToken);
        } catch (err) {
          if (claimed) await tryStore(() => store.release(`lock:${id}`, owner)); // not presented: a waiter may try
          throw err;
        }
        // presented: only release once the result is there; if it can't be stored, keep the claim until it expires,
        // so no waiter presents the rotated-away token (waiters time out with a retryable error instead)
        const stored = claimed && (await tryStore(async () => {
          await store.put(`done:${id}`, s.seal(id, r), reuseMs);
          return true; // (tryStore's undefined means it failed)
        }));
        if (stored) {
          await tryStore(() => store.release(`lock:${id}`, owner));
        }
        return r;
      }
      if (now() >= deadline) throw new RefreshError("another instance's token refresh didn't finish in time", false);
      await sleep(pollMs);
    }
  }

  return (refreshToken: string) => {
    const t = now();
    for (const [k, v] of inflight) if (v.until <= t) inflight.delete(k); // lazy expiry, no timers
    const hit = inflight.get(refreshToken);
    if (hit) return hit.result;
    const result = o.store && sealer ? shared(o.store, sealer, refreshToken) : request(refreshToken);
    inflight.set(refreshToken, { result, until: Number.POSITIVE_INFINITY });
    result.then(
      () => inflight.set(refreshToken, { result, until: now() + reuseMs }),
      () => inflight.delete(refreshToken), // failures aren't cached: the next caller may retry
    );
    return result;
  };
}

/** A store operation, or undefined when the store fails: refreshing then falls back to this process alone. */
async function tryStore<T>(op: () => Promise<T>): Promise<T | undefined> {
  try {
    return await op();
  } catch (err) {
    console.warn("token refresh store unavailable, refreshing in this process only:", err instanceof Error ? err.message : err);
    return undefined;
  }
}

type Sealer = { key(token: string): string; seal(id: string, r: Refreshed): string; open(id: string, blob: string): Refreshed | null };

/** Keys and encryption for what the store holds, derived from the app's secret (anyone reading Redis learns nothing). */
function createSealer(secret: string): Sealer {
  const derive = (info: string) => Buffer.from(hkdfSync("sha256", secret, "", `giodat-oidc-refresh-${info}`, 32));
  const macKey = derive("key");
  const encKey = derive("enc");
  return {
    key: (token) => createHmac("sha256", macKey).update(token).digest("base64url"),
    // the key is authenticated with the blob (AAD): one user's result copied under another's key doesn't open
    seal: (id, r) => {
      const iv = randomBytes(12);
      const c = createCipheriv("aes-256-gcm", encKey, iv, { authTagLength: 16 }).setAAD(Buffer.from(id));
      const body = Buffer.concat([c.update(JSON.stringify(r), "utf8"), c.final()]);
      return Buffer.concat([iv, c.getAuthTag(), body]).toString("base64url");
    },
    open: (id, blob) => {
      try {
        const raw = Buffer.from(blob, "base64url");
        // the full 16-byte tag, always: without authTagLength Node accepts a truncated one (4 bytes: 2^32 forgery tries)
        const d = createDecipheriv("aes-256-gcm", encKey, raw.subarray(0, 12), { authTagLength: 16 }).setAAD(Buffer.from(id));
        d.setAuthTag(raw.subarray(12, 28));
        const r = JSON.parse(Buffer.concat([d.update(raw.subarray(28)), d.final()]).toString("utf8")) as Refreshed;
        return typeof r.accessToken === "string" && typeof r.refreshToken === "string" && typeof r.expiresAt === "number"
          ? r : null;
      } catch {
        return null; // tampered, or sealed with another secret: as if absent
      }
    },
  };
}

/** The subset of a Redis client the store uses (node-redis `createClient()`, or a test's fake). */
export type RedisLike = {
  get(key: string): Promise<string | null>;
  set(key: string, value: string, options: { condition?: "NX"; expiration: { type: "PX"; value: number } }): Promise<string | null>;
  eval(script: string, options: { keys: string[]; arguments: string[] }): Promise<unknown>;
};

/** Deletes the key only if it still holds the caller's value (an atomic compare-and-delete). */
const RELEASE_IF_OWNER = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0";

/** A refresh store in Redis, its keys under `prefix` (one per app and client id). */
export function redisRefreshStore(client: RedisLike, prefix: string): RefreshStore {
  return {
    get: (key) => client.get(prefix + key),
    claim: async (key, owner, ttlMs) =>
      (await client.set(prefix + key, owner, { condition: "NX", expiration: { type: "PX", value: ttlMs } })) === "OK",
    put: async (key, value, ttlMs) => {
      await client.set(prefix + key, value, { expiration: { type: "PX", value: ttlMs } });
    },
    release: async (key, owner) => {
      await client.eval(RELEASE_IF_OWNER, { keys: [prefix + key], arguments: [owner] });
    },
  };
}

/** Refresh when the access token expires within `marginS` seconds. */
export function needsRefresh(expiresAt: number | undefined, nowMs: number, marginS = 60): boolean {
  return expiresAt !== undefined && nowMs >= (expiresAt - marginS) * 1000;
}

/** A refresher for the configured IdP (OIDC_ISSUER / _CLIENT_ID / _CLIENT_SECRET), or null without one; with
 * REDIS_URL (and AUTH_SECRET) shared by the app's instances, so they need no sticky sessions. */
export function refresherFromEnv(env: Env): ((refreshToken: string) => Promise<Refreshed>) | null {
  if (!env.OIDC_ISSUER) return null;
  // Next.js loads this module once per bundle (the proxy, pages, route handlers) in one
  // process. They must share in-flight refreshes, or two of them present the same rotating
  // refresh token and the IdP rejects the second (invalid_grant). Needs the proxy on the
  // Node.js runtime (Next 16's proxy always is; an edge runtime has its own globalThis).
  const g = globalThis as typeof globalThis & { __giodatRefreshes?: Map<string, Inflight> };
  const all = (g.__giodatRefreshes ??= new Map<string, Inflight>());
  const key = `${env.OIDC_ISSUER}|${env.OIDC_CLIENT_ID ?? ""}`;
  if (!all.has(key)) all.set(key, new Map());
  return createRefresher({ issuer: env.OIDC_ISSUER, clientId: env.OIDC_CLIENT_ID ?? "",
    clientSecret: env.OIDC_CLIENT_SECRET, inflight: all.get(key),
    store: env.REDIS_URL && env.AUTH_SECRET ? redisRefreshStore(redisFor(env.REDIS_URL), `giodat:oidc:${key}:`) : undefined,
    storeSecret: env.AUTH_SECRET });
}

/** One Redis connection per process (on globalThis, like the in-flight map): fails fast while it's down. */
function redisFor(url: string): RedisLike {
  const g = globalThis as typeof globalThis & { __giodatRedis?: Map<string, RedisLike> };
  const all = (g.__giodatRedis ??= new Map<string, RedisLike>());
  let client = all.get(url);
  if (!client) {
    const c = createClient({ url, disableOfflineQueue: true, // while disconnected, commands fail at once
      socket: { connectTimeout: 1_000, reconnectStrategy: (retries: number) => Math.min(200 * (retries + 1), 5_000) } });
    let warned = false;
    c.on("error", (err: unknown) => { // reconnects by itself; say so once per outage
      if (!warned) console.warn("token refresh store (Redis):", err instanceof Error ? err.message : err);
      warned = true;
    });
    c.on("ready", () => { warned = false; });
    c.connect().catch(() => {}); // the error handler has said it; reconnectStrategy keeps trying
    client = c;
    all.set(url, client);
  }
  return client;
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
