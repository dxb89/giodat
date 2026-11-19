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
  const here = pathname + req.nextUrl.search;
  if (!req.auth && !isPublic) {
    return NextResponse.redirect(new URL(`/login?next=${encodeURIComponent(here)}`, req.nextUrl.origin));
  }
  // lib/api.ts sends an expired session back here after sign-in (always set, so never the browser's)
  const headers = new Headers(req.headers);
  headers.set("x-pathname", here);
  return NextResponse.next({ request: { headers } });
});

// A proxy (Next 16's name for middleware) always runs on the Node.js runtime, like the pages: the two share token
// refreshes through one cache per process (see refresherFromEnv; invariant 15)
export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"],
};
