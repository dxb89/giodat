import assert from "node:assert/strict";
import { test } from "node:test";

import { RefreshError, createRefresher, needsRefresh } from "./oidc.ts";

/** A fake IdP: discovery + a token endpoint with rotating refresh tokens. */
function fakeIdp(opts: { fail?: number; down?: boolean } = {}) {
  const calls: { url: string; form?: URLSearchParams }[] = [];
  let n = 0;
  const used = new Set<string>();
  const fetchImpl = (async (input: string | URL | Request, init?: RequestInit) => {
    const url = String(input);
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

test("rejected refresh tokens are permanent failures; outages are not", async () => {
  const rejected = createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: fakeIdp({ fail: 400 }).fetchImpl });
  await assert.rejects(rejected("rt0"), (e: RefreshError) => e instanceof RefreshError && e.permanent);
  const flaky = createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: fakeIdp({ fail: 503 }).fetchImpl });
  await assert.rejects(flaky("rt0"), (e: RefreshError) => !e.permanent);
  const down = createRefresher({ issuer: "https://idp.test", clientId: "web", fetch: fakeIdp({ down: true }).fetchImpl });
  await assert.rejects(down("rt0"), (e: RefreshError) => !e.permanent && /unreachable/.test(e.message));
});

test("failures aren't cached, so the next request can retry", async () => {
  let fail = true;
  const ok = fakeIdp();
  const bad = fakeIdp({ fail: 503 });
  const refresh = createRefresher({ issuer: "https://idp.test", clientId: "web",
    fetch: ((i: string | URL | Request, init?: RequestInit) => (fail ? bad.fetchImpl : ok.fetchImpl)(i, init)) as typeof fetch });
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
