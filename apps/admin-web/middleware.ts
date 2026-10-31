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
  if (!req.auth && !isPublic) {
    return NextResponse.redirect(new URL("/login", req.nextUrl.origin));
  }
  return NextResponse.next();
});

export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"],
};
