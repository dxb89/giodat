import assert from "node:assert/strict";
import { test } from "node:test";

import { mintDevToken } from "./auth.ts";
import {
  type RedisLike, type RefreshStore, RefreshError, type SessionToken, createRefresher, needsRefresh, redisRefreshStore,
  refresherFromEnv, updateSessionToken,
} from "./oidc.ts";

/** A fake IdP: discovery + a token endpoint with rotating refresh tokens. */
function fakeIdp(opts: { fail?: number; down?: boolean } = {}) {
  const calls: { url: string; form?: URLSearchParams }[] = [];
  let n = 0;
  const used = new Set<string>();
  const fetchImpl = (async (input: string | URL | Request, init?: RequestInit) => {
    const url = input instanceof Request ? input.url : String(input);
    calls.push({ url, form: init?.body instanceof URLSearchParams ? init.body : undefined });
    if (url.endsWith("/.well-known/openid-configuration")) {
      return Response.json({ token_endpoint: "https://idp.test/token" });
    }
    if (opts.down) throw new TypeError("fetch failed");
    if (opts.fail) return Response.json({ error: "invalid_grant" }, { status: opts.fail });
    await new Promise((r) => setTimeout(r, 5)); // let concurrent callers pile up
    const rt = (init!.body as URLSearchParams).get("refresh_token")!;
    if (used.has(rt)) return Response.json({ error: "invalid_grant" }, { status: 400 }); // reuse detected
    used.add(rt);
    n += 1;
    return Response.json({ access_token: `at${n}`, expires_in: 600, refresh_token: `rt${n}` });
  }) as typeof fetch;
  return { fetchImpl, calls, tokenCalls: () => calls.filter((c) => c.url.endsWith("/token")) };
}

test("refresh rotates tokens and computes expiry", async () => {
  const idp = fakeIdp();
  const refresh = createRefresher({ issuer: "https://idp.test/", clientId: "web", clientSecret: "s", fetch: idp.fetchImpl,
    now: () => 1_000_000 });
  const r = await refresh("rt0");
  assert.deepEqual(r, { accessToken: "at1", expiresAt: 1000 + 600, refreshToken: "rt1" });
  const form = idp.tokenCalls()[0].form!;
  assert.equal(form.get("grant_type"), "refresh_token");
  assert.equal(form.get("client_id"), "web");
  assert.equal(form.get("client_secret"), "s");
  assert.equal(idp.calls[0].url, "https://idp.test/.well-known/openid-configuration");
});

test("concurrent and repeated refreshes of one token make one request", async () => {
  const idp = fakeIdp();
  let t = 0;
  const refresh = createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: idp.fetchImpl, now: () => t });
  // middleware + server action + 3 parallel uploads, all holding the old cookie
  const results = await Promise.all(Array.from({ length: 5 }, () => refresh("rt0")));
  assert.equal(idp.tokenCalls().length, 1);
  assert.ok(results.every((r) => r.accessToken === "at1"));
  t += 30_000;
  assert.equal((await refresh("rt0")).accessToken, "at1", "a late request with the old cookie reuses the result");
  assert.equal(idp.tokenCalls().length, 1, "old refresh token never presented twice (would trip reuse detection)");
  t += 60_000;
  await assert.rejects(refresh("rt0"), (e: RefreshError) => e.permanent); // cache expired: IdP sees reuse
});

test("refreshers sharing an in-flight map present a refresh token once (middleware + page)", async () => {
  const idp = fakeIdp();
  const inflight = new Map();
  const opts = { issuer: "https://idp.test", clientId: "web", fetch: idp.fetchImpl, inflight };
  const middleware = createRefresher(opts);
  const page = createRefresher(opts); // a second copy of the module, as Next.js bundles do
  const first = await middleware("r1");
  assert.deepEqual(await page("r1"), first);
  assert.equal(idp.tokenCalls().length, 1);
});

test("rejected refresh tokens are permanent failures; outages are not", async () => {
  const rejected = createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: fakeIdp({ fail: 400 }).fetchImpl });
  await assert.rejects(rejected("rt0"), (e: RefreshError) => e instanceof RefreshError && e.permanent);
  const flaky = createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: fakeIdp({ fail: 503 }).fetchImpl });
  await assert.rejects(flaky("rt0"), (e: RefreshError) => !e.permanent);
  // rate limited (e.g. a burst after a deploy): the refresh token is fine, keep it for the next try
  const limited = createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: fakeIdp({ fail: 429 }).fetchImpl });
  await assert.rejects(limited("rt0"), (e: RefreshError) => !e.permanent);
  const down = createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: fakeIdp({ down: true }).fetchImpl });
  await assert.rejects(down("rt0"), (e: RefreshError) => !e.permanent && /unreachable/.test(e.message));
});

test("failures aren't cached, so the next request can retry", async () => {
  let fail = true;
  const ok = fakeIdp();
  const bad = fakeIdp({ fail: 503 });
  const refresh = createRefresher({ issuer: "https://idp.test", clientId: "web",
    fetch: ((i: string | URL | Request, init?: RequestInit) => (fail ? bad.fetchImpl : ok.fetchImpl)(i, init)) });
  await assert.rejects(refresh("rt0"));
  fail = false;
  assert.equal((await refresh("rt0")).accessToken, "at1");
});

/** A shared store like Redis (expiring keys), for the app's instances in one test. */
function fakeStore(now: () => number) {
  const data = new Map<string, { value: string; until: number }>();
  const live = (k: string) => {
    const e = data.get(k);
    if (e && e.until <= now()) data.delete(k);
    return data.get(k);
  };
  const store: RefreshStore = {
    get: async (k) => live(k)?.value ?? null,
    claim: async (k, owner, ttl) => (live(k) ? false : (data.set(k, { value: owner, until: now() + ttl }), true)),
    put: async (k, v, ttl) => void data.set(k, { value: v, until: now() + ttl }),
    release: async (k, owner) => void (live(k)?.value === owner && data.delete(k)),
  };
  return { store, data };
}

const SECRET = "app-auth-secret-0123456789abcdef0123456789";

test("the app's instances share a refresh through the store: the IdP sees the refresh token once", async () => {
  const idp = fakeIdp();
  const t = { now: 0 };
  const { store, data } = fakeStore(() => t.now);
  // two instances: each its own process (own in-flight map), one store, no sticky sessions
  const instance = () => createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: idp.fetchImpl,
    now: () => t.now, store, storeSecret: SECRET, pollMs: 1 });
  const [a, b] = [instance(), instance()];
  const [ra, rb] = await Promise.all([a("rt0"), b("rt0")]);
  assert.equal(idp.tokenCalls().length, 1);
  assert.deepEqual(ra, rb);
  t.now += 30_000;
  assert.equal((await instance()("rt0")).accessToken, "at1", "a third instance, later, reuses the result too");
  assert.equal(idp.tokenCalls().length, 1);
  // the claim is released once the result is stored (else the token stays blocked after the result expires)
  assert.deepEqual([...data.keys()].filter((k) => k.startsWith("lock:")), []);
  // what the store holds says nothing: no token in keys or values
  for (const [k, v] of data) for (const secret of ["rt0", "rt1", "at1"]) {
    assert.ok(!k.includes(secret) && !v.value.includes(secret), `${secret} visible in the store`);
  }
});

test("with the store down, each instance refreshes alone (as without one)", async () => {
  const idp = fakeIdp();
  const down = async () => { throw new Error("redis down"); };
  const store: RefreshStore = { get: down, claim: down, put: down, release: down };
  const refresh = createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: idp.fetchImpl,
    store, storeSecret: SECRET });
  assert.equal((await refresh("rt0")).accessToken, "at1");
  assert.equal(idp.tokenCalls().length, 1);
});

test("an instance waiting for another's refresh takes over when that one fails", async () => {
  const t = { now: 0 };
  const { store } = fakeStore(() => t.now);
  let calls = 0;
  const flaky = (async (input: string | URL | Request) => {
    const url = input instanceof Request ? input.url : String(input);
    if (url.endsWith("/.well-known/openid-configuration")) return Response.json({ token_endpoint: "https://idp.test/token" });
    calls += 1;
    if (calls === 1) { await new Promise((r) => setTimeout(r, 5)); return new Response("", { status: 503 }); }
    return Response.json({ access_token: "at2", expires_in: 600, refresh_token: "rt2" });
  }) as typeof fetch;
  const instance = () => createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: flaky,
    now: () => t.now, store, storeSecret: SECRET, pollMs: 1 });
  const [first, second] = await Promise.allSettled([instance()("rt0"), instance()("rt0")]);
  assert.equal(first.status, "rejected");                       // the IdP was busy for the claimer
  assert.equal(second.status === "fulfilled" && second.value.accessToken, "at2"); // the waiter claimed and refreshed
});

test("an instance waiting too long gives up with a retryable error", async () => {
  const t = { now: 0 };
  const { store } = fakeStore(() => t.now);
  const stuck: RefreshStore = { ...store, claim: async () => false, get: async () => null };
  const refresh = createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: fakeIdp().fetchImpl,
    now: () => t.now, store: stuck, storeSecret: SECRET, timeoutMs: 10,
    sleep: async () => { t.now += 5_000; } });
  await assert.rejects(refresh("rt0"), (e: RefreshError) => !e.permanent && /didn't finish/.test(e.message));
});

test("a sealed result from another secret (another app) counts as absent", async () => {
  const idp = fakeIdp();
  const { store } = fakeStore(() => 0);
  const other = createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: idp.fetchImpl, now: () => 0,
    store, storeSecret: "another-apps-secret-0123456789abcdef0123" });
  await other("rt0");
  const mine = createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: idp.fetchImpl, now: () => 0,
    store, storeSecret: SECRET });
  await assert.rejects(mine("rt0")); // its own key: the IdP is asked, sees the reused token and refuses
  assert.equal(idp.tokenCalls().length, 2);
});

test("the Redis store claims with NX and an expiry, and releases only its own claim, under its prefix", async () => {
  const calls: unknown[][] = [];
  const held = new Map<string, string>();
  const client: RedisLike = {
    get: async (k) => (calls.push(["get", k]), null),
    set: async (k, v, o) => {
      calls.push(["set", k, v, o]);
      if (o.condition === "NX" && held.has(k)) return null;
      held.set(k, v);
      return "OK";
    },
    eval: async (script, o) => (calls.push(["eval", o]), held.get(o.keys[0]) === o.arguments[0] && held.delete(o.keys[0]) ? 1 : 0),
  };
  const s = redisRefreshStore(client, "p:");
  assert.equal(await s.claim("lock:a", "me", 500), true);
  assert.equal(await s.claim("lock:a", "you", 500), false);
  await s.put("done:a", "v", 60_000);
  await s.release("lock:a", "you");                            // not yours: stays
  assert.equal(held.get("p:lock:a"), "me");
  await s.release("lock:a", "me");
  assert.equal(held.has("p:lock:a"), false);
  assert.equal(await s.get("done:a"), null);
  assert.deepEqual(calls.slice(0, 3), [
    ["set", "p:lock:a", "me", { condition: "NX", expiration: { type: "PX", value: 500 } }],
    ["set", "p:lock:a", "you", { condition: "NX", expiration: { type: "PX", value: 500 } }],
    ["set", "p:done:a", "v", { expiration: { type: "PX", value: 60_000 } }],
  ]);
});

test("if the result can't be stored, the claim is kept: no waiter presents the rotated-away token", async () => {
  // the IdP rotated rt0 away for the claimer; a waiter presenting rt0 again would get invalid_grant (permanent) and
  // sign the user out; it must time out with a retryable error instead
  const idp = fakeIdp();
  const t = { now: 0 };
  const { store } = fakeStore(() => t.now);
  const noPut: RefreshStore = { ...store, put: async () => { throw new Error("redis hiccup"); } };
  const instance = (sleep?: () => Promise<void>) => createRefresher({ issuer: "https://idp.test", clientId: "web",
    fetch: idp.fetchImpl, now: () => t.now, store: noPut, storeSecret: SECRET, pollMs: 1, timeoutMs: 10, sleep });
  assert.equal((await instance()("rt0")).accessToken, "at1");
  await assert.rejects(instance(async () => { t.now += 1_000; })("rt0"), (e: RefreshError) => !e.permanent);
  assert.equal(idp.tokenCalls().length, 1, "rt0 presented once");
});

test("a result copied under another refresh token's key doesn't open", async () => {
  const idp = fakeIdp();
  const { store, data } = fakeStore(() => 0);
  const refresh = createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: idp.fetchImpl, now: () => 0,
    store, storeSecret: SECRET });
  await refresh("rt0");                                       // at1 / rt1, stored under rt0's key
  const [doneKey, sealed] = [...data].find(([k]) => k.startsWith("done:"))!;
  const victim = createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: idp.fetchImpl, now: () => 0,
    store, storeSecret: SECRET });
  // someone with write access copies it under the key another session's token (rt1) maps to
  await victim("rt1");                                        // stores rt1's own result first: find its key
  const otherKey = [...data.keys()].find((k) => k.startsWith("done:") && k !== doneKey)!;
  data.set(otherKey, { value: sealed.value, until: Number.POSITIVE_INFINITY });
  const fresh = createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: idp.fetchImpl, now: () => 0,
    store, storeSecret: SECRET });
  const calls = idp.tokenCalls().length;
  await assert.rejects(fresh("rt1"), (e: RefreshError) => e.permanent); // not served at1 from the copy: the IdP is
  assert.equal(idp.tokenCalls().length, calls + 1);                     // asked, and refuses the reused rt1
});

test("refresherFromEnv shares through Redis only with REDIS_URL and AUTH_SECRET", () => {
  assert.equal(refresherFromEnv({}), null);
  assert.ok(refresherFromEnv({ OIDC_ISSUER: "https://idp.test", OIDC_CLIENT_ID: "web" }));
  // a client is made (connecting in the background, failing fast while nothing answers); close it, or its
  // reconnect timer keeps the test process alive
  assert.ok(refresherFromEnv({ OIDC_ISSUER: "https://idp.test", OIDC_CLIENT_ID: "web",
    REDIS_URL: "redis://127.0.0.1:1", AUTH_SECRET: SECRET }));
  const clients = (globalThis as { __giodatRedis?: Map<string, { destroy(): void }> }).__giodatRedis ?? new Map<string, { destroy(): void }>();
  assert.equal(clients.size, 1);
  for (const c of clients.values()) c.destroy();
  clients.clear();
});

test("needsRefresh uses a safety margin", () => {
  assert.equal(needsRefresh(undefined, 0), false);
  assert.equal(needsRefresh(1000, 900_000), false); // 100 s left
  assert.equal(needsRefresh(1000, 950_000), true); // 50 s left, margin 60
  assert.equal(needsRefresh(1000, 1_001_000), true);
});

// ---------------------------------------------------------------- the jwt callback step
const ENV = { DEV_JWT_SECRET: "test-secret-0123456789abcdef0123456789" };
const NOW = 1_800_000_000_000;
const jwtFor = async (roles: string) =>
  (await mintDevToken({ user_id: "ann", tenant_id: "acme", roles }, ENV, new Set(["tenant_admin", "platform_admin"])))!
    .accessToken;
const quiet = async (fn: () => Promise<void>) => {
  const warn = console.warn;
  console.warn = () => {};
  try { await fn(); } finally { console.warn = warn; }
};

test("OIDC sign-in keeps the tokens and who they're for", async () => {
  const token: SessionToken = {};
  const access = await jwtFor("tenant_admin");
  await updateSessionToken(token, { account: { provider: "oidc", access_token: access, expires_at: 99, refresh_token: "r1" } },
    null, NOW);
  assert.deepEqual(token, { accessToken: access, expiresAt: 99, refreshToken: "r1", refreshError: undefined,
    userId: "ann", tenantId: "acme", roles: ["tenant_admin"] });
});

test("dev sign-in drops any refresh token", async () => {
  const token: SessionToken = { refreshToken: "old" };
  await updateSessionToken(token, { user: { accessToken: await jwtFor(""), expiresAt: 5 } }, null, NOW);
  assert.equal(token.refreshToken, undefined);
  assert.equal(token.userId, "ann");
});

test("refresh shortly before expiry, and re-read the roles from the new token", async () => {
  const token: SessionToken = { accessToken: await jwtFor("tenant_admin"), expiresAt: NOW / 1000 + 30, refreshToken: "r1",
    userId: "ann", tenantId: "acme", roles: ["tenant_admin"] };
  const fresh = await jwtFor("platform_admin"); // e.g. the admin's role changed at the IdP
  await updateSessionToken(token, {}, async (rt) => {
    assert.equal(rt, "r1");
    return { accessToken: fresh, expiresAt: NOW / 1000 + 600, refreshToken: "r2" };
  }, NOW);
  assert.equal(token.accessToken, fresh);
  assert.equal(token.refreshToken, "r2");
  assert.deepEqual(token.roles, ["platform_admin"]);
});

test("no refresh while the token is still good", async () => {
  const token: SessionToken = { accessToken: await jwtFor(""), expiresAt: NOW / 1000 + 3600, refreshToken: "r1", userId: "ann" };
  await updateSessionToken(token, {}, async () => assert.fail("refreshed too early"), NOW);
  assert.equal(token.refreshToken, "r1");
});

test("a rejected refresh token is dropped; an unreachable IdP is retried later", async () => {
  const access = await jwtFor("");
  const expiring = (): SessionToken => ({ accessToken: access, expiresAt: NOW / 1000 + 10, refreshToken: "r1", userId: "ann" });
  const rejected = expiring();
  await quiet(() => updateSessionToken(rejected, {}, async () => { throw new RefreshError("invalid_grant", true); }, NOW));
  assert.equal(rejected.refreshToken, undefined);
  assert.equal(rejected.accessToken, access); // kept until it expires
  const unreachable = expiring();
  await quiet(() => updateSessionToken(unreachable, {}, async () => { throw new RefreshError("timeout", false); }, NOW));
  assert.equal(unreachable.refreshToken, "r1");
  assert.equal(unreachable.refreshError, "timeout");
});
