// Auth.js v5. Production: OIDC against your IdP; its access token is forwarded
// to the searchsvc API, which verifies it (signature, iss, aud, roles).
// Development: a form that mints HS256 tokens with the API's dev secret.
import NextAuth, { type NextAuthConfig } from "next-auth";
import Credentials from "next-auth/providers/credentials";

import { devLoginEnabled, mintDevToken, sessionMaxAge, withinSessionLimit } from "@searchsvc/shared/auth";
import { refresherFromEnv, updateSessionToken } from "@searchsvc/shared/oidc";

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
    refreshToken?: string;
    refreshError?: string;
    signedInAt?: number;
    userId?: string;
    tenantId?: string;
    roles?: string[];
  }
}

const ALLOWED_DEV_ROLES = new Set(["tenant_admin", "platform_admin"]);

// IdP access tokens are short-lived (often 5–60 min): renew them quietly within
// the session (DEV_TOKEN_TTL_S caps it) instead of sending admins back to /login.
const OIDC_SCOPE = process.env.OIDC_SCOPE ?? "openid email profile offline_access";
const refreshAccessToken = refresherFromEnv(process.env);

const providers: NextAuthConfig["providers"] = [];

if (process.env.OIDC_ISSUER) {
  providers.push({
    id: "oidc",
    name: "Single sign-on",
    type: "oidc",
    issuer: process.env.OIDC_ISSUER,
    clientId: process.env.OIDC_CLIENT_ID,
    clientSecret: process.env.OIDC_CLIENT_SECRET,
    // offline_access asks for a refresh token (some IdPs grant one without it)
    authorization: { params: { scope: OIDC_SCOPE } },
  });
}

// Credentials() reports id "credentials" (ours lives in .options), so the flag is kept separately
const devLogin = devLoginEnabled(process.env);
if (devLogin) {
  providers.push(
    Credentials({
      id: "dev",
      name: "Development login",
      credentials: { user_id: {}, tenant_id: {}, roles: {}, email: {} },
      authorize: (input) => mintDevToken(input ?? {}, process.env, ALLOWED_DEV_ROLES),
    }),
  );
}

// The operator console sets a shorter session (SESSION_MAX_AGE_S): a hard limit from sign-in, not only idle time.
const maxAge = sessionMaxAge(process.env);

export const config = {
  providers,
  session: { strategy: "jwt", maxAge },
  pages: { signIn: "/login" },
  callbacks: {
    async jwt({ token, user, account }) {
      if (!withinSessionLimit(token, Boolean(account), maxAge)) return null; // signed out: sign in again
      await updateSessionToken(token, { user, account }, refreshAccessToken);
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
  dev: devLogin,
};
