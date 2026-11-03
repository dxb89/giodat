import assert from "node:assert/strict";
import { test } from "node:test";

import { ApiError, buildUrl, forwardedClientIp, request } from "./http.ts";

type Call = { url: string; init: RequestInit };

function fakeFetch(status: number, body: unknown, calls: Call[] = []): typeof fetch {
  return (async (url: string, init: RequestInit) => {
    calls.push({ url, init });
    const text = body === undefined ? null : typeof body === "string" ? body : JSON.stringify(body);
    return new Response(text, { status });
  }) as unknown as typeof fetch;
}

test("buildUrl joins and drops empty params", () => {
  assert.equal(buildUrl("http://api:8000/", "/v1/admin/users", { q: "al i", status: "", limit: 50, x: undefined }),
    "http://api:8000/v1/admin/users?q=al+i&limit=50");
  assert.throws(() => buildUrl("http://api", "v1/x"));
});

test("buildUrl refuses paths that climb to another route", () => {
  // e.g. a server action called with version "../../victim": DELETE /v1/files/victim
  for (const v of ["../../victim", "%2e%2e/%2E%2E/victim", ".%2e/x", "./x", ".."]) {
    assert.throws(() => buildUrl("http://api", `/v1/files/abc/versions/${v}`), /dot segments/, v);
  }
  assert.throws(() => buildUrl("http://api", "/v1/files/../admin?x=1"), /dot segments/);
  // dots inside a segment, an encoded slash or dots in the query are not traversal
  assert.equal(buildUrl("http://api", "/v1/files/a..b/x.y"), "http://api/v1/files/a..b/x.y");
  assert.equal(buildUrl("http://api", `/v1/files/${encodeURIComponent("../x")}`), "http://api/v1/files/..%2Fx");
  assert.equal(buildUrl("http://api", "/v1/search", { q: "../.." }), "http://api/v1/search?q=..%2F..");
});

test("request sends bearer token, JSON body and request id", async () => {
  const calls: Call[] = [];
  const out = await request<{ ok: boolean }>("http://api", "tok", "/v1/x",
    { method: "PATCH", body: { plan: "pro" }, requestId: "req-12345678" }, fakeFetch(200, { ok: true }, calls));
  assert.deepEqual(out, { ok: true });
  const h = calls[0].init.headers as Record<string, string>;
  assert.equal(h.Authorization, "Bearer tok");
  assert.equal(h["Content-Type"], "application/json");
  assert.equal(h["X-Request-Id"], "req-12345678");
  assert.equal(calls[0].init.method, "PATCH");
  assert.equal(calls[0].init.body, JSON.stringify({ plan: "pro" }));
});

test("API errors keep the code and message", async () => {
  await assert.rejects(
    request("http://api", "t", "/v1/admin/users", {}, fakeFetch(403, { error: "forbidden", message: "needs admin" })),
    (e: unknown) => e instanceof ApiError && e.status === 403 && e.code === "forbidden" && e.isForbidden &&
      e.message === "needs admin",
  );
  await assert.rejects(request("http://api", "t", "/v1/x", {}, fakeFetch(502, "<html>bad gateway</html>")),
    (e: unknown) => e instanceof ApiError && e.status === 502 && e.code === "http_error");
  await assert.rejects(request("http://api", "t", "/v1/x", {}, fakeFetch(401, { error: "unauthorized" })),
    (e: unknown) => e instanceof ApiError && e.isAuth);
});

test("network failures become 503 unreachable", async () => {
  const boom = (async () => { throw new TypeError("connect ECONNREFUSED"); }) as unknown as typeof fetch;
  await assert.rejects(request("http://api", "t", "/v1/x", {}, boom),
    (e: unknown) => e instanceof ApiError && e.status === 503 && e.code === "unreachable");
});

test("empty 2xx body is allowed", async () => {
  assert.equal(await request("http://api", "t", "/v1/x", { method: "POST" }, fakeFetch(204, undefined)), undefined);
});

test("extra headers are sent but can't override the bearer token", async () => {
  const calls: Call[] = [];
  await request("http://api", "tok", "/v1/x",
    { headers: { "If-Match": "3", Authorization: "Bearer evil" } }, fakeFetch(200, {}, calls));
  const h = calls[0].init.headers as Record<string, string>;
  assert.equal(h["If-Match"], "3");
  assert.equal(h.Authorization, "Bearer tok");
});

test("forwardedClientIp: only the hop the nearest proxy added", () => {
  assert.equal(forwardedClientIp("203.0.113.7"), "203.0.113.7");
  // a browser-sent value first, the proxy's append last: the forged part is dropped
  assert.equal(forwardedClientIp("1.2.3.4, 203.0.113.7"), "203.0.113.7");
  assert.equal(forwardedClientIp(" 2001:db8::1 "), "2001:db8::1");
  assert.equal(forwardedClientIp(null), null);
  assert.equal(forwardedClientIp(""), null);
  assert.equal(forwardedClientIp("203.0.113.7, "), null); // empty last hop: trust nothing
  assert.equal(forwardedClientIp("x".repeat(46)), null);
});
