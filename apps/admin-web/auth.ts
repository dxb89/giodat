// Auth.js v5. Production: OIDC against your IdP; its access token is forwarded
// to the searchsvc API, which verifies it (signature, iss, aud, roles).
// Development: a form that mints HS256 tokens with the API's dev secret.
import NextAuth, { type NextAuthConfig } from "next-auth";
import Credentials from "next-auth/providers/credentials";

import { DEV_TOKEN_TTL_S, devLoginEnabled, mintDevToken, uiClaims } from "@searchsvc/shared/auth";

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

const ALLOWED_DEV_ROLES = new Set(["tenant_admin", "platform_admin"]);

const providers: NextAuthConfig["providers"] = [];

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
      } else if (user?.accessToken) {
        token.accessToken = user.accessToken;
        token.expiresAt = user.expiresAt;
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
