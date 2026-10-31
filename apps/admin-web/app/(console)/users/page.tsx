import Link from "next/link";

import { setUserStatus } from "@/app/actions";
import { PurgeForm } from "@/components/PurgeForm";
import { ErrorNotice, StatusPill } from "@/components/ui";
import { tryApi } from "@/lib/api";
import { first, relativeTime } from "@searchsvc/shared/format";
import { ApiError } from "@searchsvc/shared/http";
import type { Account, Me } from "@searchsvc/shared/types";

type Props = { searchParams: Promise<Record<string, string | string[] | undefined>> };

export default async function UsersPage({ searchParams }: Props) {
  const params = await searchParams;
  const q = first(params.q) ?? "";
  const status = first(params.status) ?? "";
  const cursor = first(params.cursor);
  const [page, me] = await Promise.all([
    tryApi<{ users: Account[]; next_cursor: string | null }>("/v1/admin/users", {
      query: { q, status, cursor, limit: 50 },
    }),
    tryApi<Me>("/v1/me"),
  ]);
  if (page instanceof ApiError) return <ErrorNotice error={page} />;
  const self = me instanceof ApiError ? "" : me.user.user_id;
  const nextHref = page.next_cursor
    ? `/users?${new URLSearchParams({ q, status, cursor: page.next_cursor }).toString()}`
    : null;

  return (
    <>
      <header className="page-header">
        <h1>Users</h1>
        <form className="filters" method="get">
          <input name="q" placeholder="Search name, email or id" defaultValue={q} maxLength={100} />
          <select name="status" defaultValue={status}>
            <option value="">All</option>
            <option value="active">Active</option>
            <option value="deactivated">Deactivated</option>
          </select>
          <button>Filter</button>
        </form>
      </header>
      <p className="muted small">
        Users appear after their first sign-in. Deactivation takes effect within 30 seconds.
      </p>
      <table className="table">
        <thead>
          <tr>
            <th>User</th>
            <th>Status</th>
            <th>Last seen</th>
            <th aria-label="Actions" />
          </tr>
        </thead>
        <tbody>
          {page.users.map((u) => (
            <tr key={u.user_id}>
              <td>
                <div>{u.display_name || u.user_id}</div>
                <div className="muted small">
                  {u.email ?? "no email"} · <code>{u.user_id}</code>
                </div>
              </td>
              <td>
                <StatusPill status={u.status} />
              </td>
              <td>{relativeTime(u.last_seen_at)}</td>
              <td className="actions">
                {u.user_id === self ? (
                  <span className="muted small">you</span>
                ) : (
                  <>
                    {u.status === "active" ? (
                      <form action={setUserStatus.bind(null, u.user_id, "deactivated")}>
                        <button>Deactivate</button>
                      </form>
                    ) : (
                      <form action={setUserStatus.bind(null, u.user_id, "active")}>
                        <button>Activate</button>
                      </form>
                    )}
                    <PurgeForm userId={u.user_id} />
                  </>
                )}
              </td>
            </tr>
          ))}
          {page.users.length === 0 ? (
            <tr>
              <td colSpan={4} className="muted">No users match.</td>
            </tr>
          ) : null}
        </tbody>
      </table>
      {nextHref ? <Link href={nextHref} className="pager">Next page →</Link> : null}
    </>
  );
}
