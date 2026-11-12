import Link from "next/link";
import { redirect } from "next/navigation";
import type { ReactNode } from "react";

import { logout } from "@/app/actions";
import { auth } from "@/auth";
import { ErrorNotice } from "@/components/ui";
import { tryApi } from "@/lib/api";
import { ApiError } from "@giodat/shared/http";
import type { Me } from "@giodat/shared/types";

export default async function ConsoleLayout({ children }: { children: ReactNode }) {
  const session = await auth();
  if (!session?.accessToken) redirect("/login");

  // The API decides roles; the token's claims are only a hint.
  const me = await tryApi<Me>("/v1/me");
  if (me instanceof ApiError) {
    return (
      <main className="page">
        <ErrorNotice error={me} />
        <form action={logout}><button>Sign out</button></form>
      </main>
    );
  }
  const { is_admin, is_platform_admin } = me.user;

  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="brand">Giodat</div>
        <div className="tenant">{me.tenant.name || me.tenant.tenant_id}</div>
        <nav>
          {is_admin ? (
            <>
              <Link href="/usage">Usage</Link>
              <Link href="/billing">Billing</Link>
              <Link href="/users">Users</Link>
              <Link href="/audit">Audit log</Link>
            </>
          ) : null}
          {is_platform_admin ? <Link href="/platform">Platform</Link> : null}
          {is_platform_admin ? <Link href="/platform/billing">Billing (all)</Link> : null}
        </nav>
        <div className="whoami">
          <div>{me.user.display_name || me.user.user_id}</div>
          <div className="muted">{me.user.email}</div>
          <form action={logout}>
            <button className="link">Sign out</button>
          </form>
        </div>
      </aside>
      <main className="page">
        {is_admin || is_platform_admin ? (
          children
        ) : (
          <div className="notice warn">
            <strong>No admin access.</strong> This console needs the <code>tenant_admin</code> or{" "}
            <code>platform_admin</code> role.
          </div>
        )}
      </main>
    </div>
  );
}
