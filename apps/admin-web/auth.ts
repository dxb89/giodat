// Auth.js v5. Production: OIDC against your IdP; its access token is forwarded
// to the searchsvc API, which verifies it (signature, iss, aud, roles).
// Development: a form that mints HS256 tokens with the API's dev secret.
import NextAuth, { type NextAuthConfig } from "next-auth";
import Credentials from "next-auth/providers/credentials";
import { SignJWT, decodeJwt } from "jose";

declare module "next-auth" {
  interface Session {
    accessToken?: string;
    expiresAt?: number;
    userId: string;
    tenantId: string;
    roles: string[];
  }
  interface User {
    accessToken?: string;
    expiresAt?: number;
  }
}

declare module "@auth/core/jwt" {
  interface JWT {
    accessToken?: string;
    expiresAt?: number;
    userId?: string;
    tenantId?: string;
    roles?: string[];
  }
}

const ID = /^[A-Za-z0-9_-]{1,64}$/;
const ALLOWED_DEV_ROLES = new Set(["tenant_admin", "platform_admin"]);
const DEV_TTL_S = 8 * 3600;

async function mintDevToken(input: Record<string, unknown>) {
  const secret = process.env.DEV_JWT_SECRET;
  if (!secret) throw new Error("DEV_JWT_SECRET is not set");
  const userId = String(input.user_id ?? "").trim();
  const tenantId = String(input.tenant_id ?? "").trim();
  if (!ID.test(userId) || !ID.test(tenantId)) return null;
  const roles = String(input.roles ?? "")
    .split(",")
    .map((r) => r.trim())
    .filter((r) => ALLOWED_DEV_ROLES.has(r));
  const email = String(input.email ?? "").trim() || undefined;
  const now = Math.floor(Date.now() / 1000);
  const token = await new SignJWT({ tenant_id: tenantId, roles, email, name: userId })
    .setProtectedHeader({ alg: "HS256" })
    .setSubject(userId)
    .setIssuer(process.env.DEV_JWT_ISSUER ?? "searchsvc-dev")
    .setAudience(process.env.DEV_JWT_AUDIENCE ?? "searchsvc")
    .setIssuedAt(now)
    .setExpirationTime(now + DEV_TTL_S)
    .sign(new TextEncoder().encode(secret));
  return { id: userId, name: userId, email: email ?? null, accessToken: token, expiresAt: now + DEV_TTL_S };
}

const providers: NextAuthConfig["providers"] = [];
// Credentials() reports id "credentials" (ours lives in .options), so track it here
let devLoginEnabled = false;

if (process.env.OIDC_ISSUER) {
  providers.push({
    id: "oidc",
    name: "Single sign-on",
    type: "oidc",
    issuer: process.env.OIDC_ISSUER,
    clientId: process.env.OIDC_CLIENT_ID,
    clientSecret: process.env.OIDC_CLIENT_SECRET,
    authorization: { params: { scope: "openid email profile" } },
  });
}

if (process.env.ALLOW_DEV_LOGIN === "true") {
  if (process.env.NODE_ENV === "production" && process.env.DEV_LOGIN_IN_PRODUCTION_BUILD !== "true") {
    console.warn("ALLOW_DEV_LOGIN is set in a production build without DEV_LOGIN_IN_PRODUCTION_BUILD=true; dev login disabled");
  } else {
    devLoginEnabled = true;
    providers.push(
      Credentials({
        id: "dev",
        name: "Development login",
        credentials: { user_id: {}, tenant_id: {}, roles: {}, email: {} },
        authorize: (input) => mintDevToken(input ?? {}),
      }),
    );
  }
}

export const config = {
  providers,
  session: { strategy: "jwt", maxAge: DEV_TTL_S },
  pages: { signIn: "/login" },
  callbacks: {
    async jwt({ token, user, account }) {
      // first sign-in: capture the API access token
      if (account?.provider === "oidc" && account.access_token) {
        token.accessToken = account.access_token;
        token.expiresAt = account.expires_at;
      } else if (user?.accessToken) {
        token.accessToken = user.accessToken;
        token.expiresAt = user.expiresAt;
      }
      if (token.accessToken && !token.userId) {
        // for UI decisions only (menus); the API re-verifies everything
        const claims = decodeJwt(token.accessToken);
        token.userId = String(claims.sub ?? "");
        token.tenantId = String(claims.tenant_id ?? "");
        token.roles = Array.isArray(claims.roles) ? claims.roles.map(String) : [];
      }
      return token;
    },
    async session({ session, token }) {
      // The session carries the access token for *server-side* API calls.
      // middleware.ts blocks GET /api/auth/session so browser JS can't read it.
      session.accessToken = token.accessToken;
      session.expiresAt = token.expiresAt;
      session.userId = token.userId ?? "";
      session.tenantId = token.tenantId ?? "";
      session.roles = token.roles ?? [];
      return session;
    },
  },
} satisfies NextAuthConfig;

export const { handlers, auth, signIn, signOut } = NextAuth(config);

export const authProviders = {
  oidc: Boolean(process.env.OIDC_ISSUER),
  dev: devLoginEnabled,
};
