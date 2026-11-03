import assert from "node:assert/strict";
import { test } from "node:test";

import { mintDevToken } from "./auth.ts";
import { RefreshError, type SessionToken, createRefresher, needsRefresh, updateSessionToken } from "./oidc.ts";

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
