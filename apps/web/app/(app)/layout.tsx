import Link from "next/link";
import { redirect } from "next/navigation";
import type { ReactNode } from "react";

import { logout } from "@/app/actions";
import { auth } from "@/auth";

export default async function AppLayout({ children }: { children: ReactNode }) {
  const session = await auth();
  if (!session?.accessToken) redirect("/login");
  return (
    <>
      <header className="topbar">
        <Link href="/files" className="brand">searchsvc</Link>
        <nav>
          <Link href="/files">My files</Link>
          <Link href="/shared">Shared with me</Link>
          <Link href="/search">Search</Link>
          <Link href="/ask">Ask</Link>
        </nav>
        <form action={logout} className="whoami">
          <span className="muted small">{session.user?.name ?? session.userId}</span>
          <button className="link">Sign out</button>
        </form>
      </header>
      <main className="page">{children}</main>
    </>
  );
}
