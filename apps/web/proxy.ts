import { NextResponse } from "next/server";

import { auth } from "@/auth";

// Every page needs a session. The session JSON endpoint is blocked because our
// session object carries the API access token (used only server-side); we sign
// in/out with server actions, so the browser never needs that endpoint.
export default auth((req) => {
  const { pathname } = req.nextUrl;
  if (pathname === "/api/auth/session") {
    return new NextResponse("Not found", { status: 404 });
  }
  const isPublic = pathname === "/login" || pathname.startsWith("/api/auth");
  // Server actions check the session themselves. Redirecting one here would
  // make Next.js navigate the page to /login, killing any upload in progress;
  // upload actions answer "session_expired" instead and the queue pauses.
  const isServerAction = req.method === "POST" && req.headers.has("next-action");
  if (!req.auth && !isPublic && !isServerAction) {
    // come back here after signing in (login validates `next` is a local path)
    const login = new URL("/login", req.nextUrl.origin);
    if (req.method === "GET" && pathname !== "/") login.searchParams.set("next", pathname + req.nextUrl.search);
    return NextResponse.redirect(login);
  }
  // lib/api.ts sends an expired session back here after sign-in (always set, so never the browser's)
  const headers = new Headers(req.headers);
  headers.set("x-pathname", pathname + req.nextUrl.search);
  return NextResponse.next({ request: { headers } });
});

// A proxy (Next 16's name for middleware) always runs on the Node.js runtime, like the pages: the two share token
// refreshes through one cache per process (see refresherFromEnv; invariant 15)
export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"],
};
