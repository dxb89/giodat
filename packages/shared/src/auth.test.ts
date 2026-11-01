import assert from "node:assert/strict";
import { test } from "node:test";

import { jwtVerify } from "jose";

import { DEV_TOKEN_TTL_S, devLoginEnabled, mintDevToken, uiClaims, usableToken } from "./auth.ts";

const ENV = { DEV_JWT_SECRET: "test-secret-0123456789abcdef0123456789", DEV_JWT_ISSUER: "iss", DEV_JWT_AUDIENCE: "aud" };
const NOW = 1_800_000_000_000;

test("dev token: what the API verifies (HS256 secret, iss, aud, sub, tenant, exp)", async () => {
  const user = await mintDevToken({ user_id: " alice ", tenant_id: "acme", email: "a@acme.test", name: "Alice" }, ENV,
    undefined, NOW);
  assert.ok(user);
  const { payload } = await jwtVerify(user.accessToken, new TextEncoder().encode(ENV.DEV_JWT_SECRET),
    { issuer: "iss", audience: "aud", currentDate: new Date(NOW) });
  assert.equal(payload.sub, "alice");
  assert.equal(payload.tenant_id, "acme");
  assert.equal(payload.email, "a@acme.test");
  assert.equal(payload.name, "Alice");
  assert.deepEqual(payload.roles, []);
  assert.equal(user.expiresAt, NOW / 1000 + DEV_TOKEN_TTL_S);
  assert.equal(payload.exp, user.expiresAt);
});

test("dev token: name defaults to the user id; invalid ids are refused", async () => {
  assert.equal((await mintDevToken({ user_id: "bob", tenant_id: "acme" }, ENV))?.name, "bob");
  assert.equal(await mintDevToken({ user_id: "bob smith", tenant_id: "acme" }, ENV), null);
  assert.equal(await mintDevToken({ user_id: "bob", tenant_id: "" }, ENV), null);
  await assert.rejects(mintDevToken({ user_id: "bob", tenant_id: "acme" }, {}), /DEV_JWT_SECRET/);
});

test("dev token: only allowed roles get in", async () => {
  const input = { user_id: "op", tenant_id: "acme", roles: "tenant_admin, root ,platform_admin" };
  const admin = await mintDevToken(input, ENV, new Set(["tenant_admin", "platform_admin"]));
  assert.deepEqual(uiClaims(admin!.accessToken).roles, ["tenant_admin", "platform_admin"]);
  const user = await mintDevToken(input, ENV); // the user app allows none
  assert.deepEqual(uiClaims(user!.accessToken).roles, []);
});

test("devLoginEnabled: production builds need the extra switch", () => {
  const warn = console.warn;
  console.warn = () => {};
  try {
    assert.equal(devLoginEnabled({}), false);
    assert.equal(devLoginEnabled({ ALLOW_DEV_LOGIN: "1" }), false); // only "true"
    assert.equal(devLoginEnabled({ ALLOW_DEV_LOGIN: "true", NODE_ENV: "development" }), true);
    assert.equal(devLoginEnabled({ ALLOW_DEV_LOGIN: "true", NODE_ENV: "production" }), false);
    assert.equal(devLoginEnabled({ ALLOW_DEV_LOGIN: "true", NODE_ENV: "production", DEV_LOGIN_IN_PRODUCTION_BUILD: "true" }),
      true);
  } finally {
    console.warn = warn;
  }
});

test("usableToken: missing or expired -> null", () => {
  assert.equal(usableToken(null), null);
  assert.equal(usableToken({}), null);
  assert.equal(usableToken({ accessToken: "t", expiresAt: NOW / 1000 - 1 }, NOW), null);
  assert.equal(usableToken({ accessToken: "t", expiresAt: NOW / 1000 + 60 }, NOW), "t");
  assert.equal(usableToken({ accessToken: "t" }, NOW), "t"); // no expiry known
});
