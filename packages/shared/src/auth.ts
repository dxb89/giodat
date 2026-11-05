// Sign-in pieces both Next apps share, framework-free so they can be unit-tested.
// The Auth.js wiring (providers, callbacks, type augmentation) stays in apps/*/auth.ts.
import { SignJWT, decodeJwt } from "jose";

import { text } from "./format.ts";

export type Env = Record<string, string | undefined>;

/** Lifetime of a dev token, and of the session that holds it. */
export const DEV_TOKEN_TTL_S = 8 * 3600;

const ID = /^[A-Za-z0-9_-]{1,64}$/;

/** Session length: SESSION_MAX_AGE_S when it's a positive number below DEV_TOKEN_TTL_S, else DEV_TOKEN_TTL_S. */
export function sessionMaxAge(env: Env): number {
  const n = Number(env.SESSION_MAX_AGE_S);
  return n > 0 ? Math.min(n, DEV_TOKEN_TTL_S) : DEV_TOKEN_TTL_S;
}

/** Auth.js renews a JWT session's expiry whenever it's read, so its maxAge is only an idle
 *  timeout. This caps a session at maxAge from sign-in: it stamps `signedInAt` (on sign-in, or
 *  on a session from before this check existed) and returns false once the session is older. */
export function withinSessionLimit(
  token: { signedInAt?: number }, signingIn: boolean, maxAge: number, now = Date.now() / 1000,
): boolean {
  if (signingIn || token.signedInAt === undefined) token.signedInAt = now;
  return now - token.signedInAt <= maxAge;
}

/** Dev login needs ALLOW_DEV_LOGIN=true; a production build also needs
 *  DEV_LOGIN_IN_PRODUCTION_BUILD=true (compose sets it for the local stack only). */
export function devLoginEnabled(env: Env): boolean {
  if (env.ALLOW_DEV_LOGIN !== "true") return false;
  if (env.NODE_ENV === "production" && env.DEV_LOGIN_IN_PRODUCTION_BUILD !== "true") {
    console.warn("ALLOW_DEV_LOGIN is set in a production build without DEV_LOGIN_IN_PRODUCTION_BUILD=true; dev login disabled");
    return false;
  }
  return true;
}

export type DevUser = { id: string; name: string; email: string | null; accessToken: string; expiresAt: number };

/** An HS256 token shaped like the IdP's, signed with the API's dev secret
 *  (DEV_JWT_SECRET / _ISSUER / _AUDIENCE). Null when the ids are invalid.
 *  `allowedRoles`: the roles the form may ask for (the admin console); none otherwise. */
export async function mintDevToken(
  input: Record<string, unknown>,
  env: Env,
  allowedRoles: ReadonlySet<string> = new Set(),
  nowMs: number = Date.now(),
): Promise<DevUser | null> {
  const secret = env.DEV_JWT_SECRET;
  if (!secret) throw new Error("DEV_JWT_SECRET is not set");
  const userId = text(input.user_id).trim();
  const tenantId = text(input.tenant_id).trim();
  if (!ID.test(userId) || !ID.test(tenantId)) return null;
  const roles = text(input.roles).split(",").map((r) => r.trim()).filter((r) => allowedRoles.has(r));
  const email = text(input.email).trim() || undefined;
  const name = text(input.name).trim().slice(0, 100) || userId;
  const now = Math.floor(nowMs / 1000);
  // email_verified: dev login trusts what was typed (the API ignores unverified emails)
  const token = await new SignJWT({ tenant_id: tenantId, roles, email, email_verified: email !== undefined, name })
    .setProtectedHeader({ alg: "HS256" })
    .setSubject(userId)
    // stateful: the API's JWT_ISSUER/JWT_AUDIENCE must match; renamed when public (DESIGN_LOG 26)
    .setIssuer(env.DEV_JWT_ISSUER ?? "searchsvc-dev")
    .setAudience(env.DEV_JWT_AUDIENCE ?? "searchsvc")
    .setIssuedAt(now)
    .setExpirationTime(now + DEV_TOKEN_TTL_S)
    .sign(new TextEncoder().encode(secret));
  return { id: userId, name, email: email ?? null, accessToken: token, expiresAt: now + DEV_TOKEN_TTL_S };
}

/** Who the token is for, for UI decisions only (menus): the API re-verifies everything. */
export function uiClaims(accessToken: string): { userId: string; tenantId: string; roles: string[] } {
  const claims = decodeJwt(accessToken);
  return {
    userId: String(claims.sub ?? ""),
    tenantId: text(claims.tenant_id),
    roles: Array.isArray(claims.roles) ? claims.roles.map(String) : [],
  };
}

/** The session's API token, or null when there is none or it has expired. */
export function usableToken(
  session: { accessToken?: string; expiresAt?: number } | null | undefined,
  nowMs: number = Date.now(),
): string | null {
  const token = session?.accessToken;
  if (!token || (session.expiresAt && session.expiresAt * 1000 < nowMs)) return null;
  return token;
}
