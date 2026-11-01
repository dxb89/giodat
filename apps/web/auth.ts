// Auth.js v5 for the end-user app. Production: OIDC against your IdP; its
// access token is forwarded to the searchsvc API, which verifies it.
// Development: a form that mints HS256 tokens with the API's dev secret.
import NextAuth, { type NextAuthConfig } from "next-auth";
import Credentials from "next-auth/providers/credentials";

import { DEV_TOKEN_TTL_S, devLoginEnabled, mintDevToken, uiClaims } from "@searchsvc/shared/auth";
import { RefreshError, createRefresher, needsRefresh } from "@searchsvc/shared/oidc";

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
    userId?: string;
    tenantId?: string;
    roles?: string[];
  }
}

// ---------------------------------------------------------------- OIDC token refresh
// IdP access tokens are short-lived (often 5–60 min). Without refresh, a user
// mid-upload is logged out (the upload queue pauses, but it shouldn't have to).
const OIDC_SCOPE = process.env.OIDC_SCOPE ?? "openid email profile offline_access";
const refreshAccessToken = process.env.OIDC_ISSUER
  ? createRefresher({
      issuer: process.env.OIDC_ISSUER,
      clientId: process.env.OIDC_CLIENT_ID ?? "",
      clientSecret: process.env.OIDC_CLIENT_SECRET,
    })
  : null;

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
      credentials: { user_id: {}, tenant_id: {}, email: {}, name: {} },
      authorize: (input) => mintDevToken(input ?? {}, process.env),
    }),
  );
}

export const config = {
  providers,
  session: { strategy: "jwt", maxAge: DEV_TOKEN_TTL_S },
  pages: { signIn: "/login" },
  callbacks: {
    async jwt({ token, user, account }) {
      // first sign-in: capture the API access token
      if (account?.provider === "oidc" && account.access_token) {
        token.accessToken = account.access_token;
        token.expiresAt = account.expires_at;
        token.refreshToken = account.refresh_token;
        token.refreshError = undefined;
      } else if (user?.accessToken) {
        token.accessToken = user.accessToken; // dev login: 8 h token, no refresh
        token.expiresAt = user.expiresAt;
        token.refreshToken = undefined;
      } else if (refreshAccessToken && token.refreshToken && needsRefresh(token.expiresAt, Date.now())) {
        try {
          const r = await refreshAccessToken(token.refreshToken);
          token.accessToken = r.accessToken;
          token.expiresAt = r.expiresAt;
          token.refreshToken = r.refreshToken;
          token.refreshError = undefined;
        } catch (err) {
          // Keep the old token: once it expires, pages send the user to /login
          // and the upload queue pauses for a sign-in. Stop retrying a refresh
          // token the IdP rejected; keep it if the IdP was just unreachable.
          console.warn("access token refresh failed:", err instanceof Error ? err.message : err);
          token.refreshError = err instanceof Error ? err.message : String(err);
          if (err instanceof RefreshError && err.permanent) token.refreshToken = undefined;
        }
      }
      if (token.accessToken && !token.userId) {
        const claims = uiClaims(token.accessToken); // for menus only: the API re-verifies everything
        token.userId = claims.userId;
        token.tenantId = claims.tenantId;
        token.roles = claims.roles;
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
  dev: devLogin,
};
