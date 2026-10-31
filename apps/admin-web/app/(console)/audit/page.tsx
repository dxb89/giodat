import Link from "next/link";

import { ErrorNotice } from "@/components/ui";
import { tryApi } from "@/lib/api";
import { first, formatTime } from "@searchsvc/shared/format";
import { ApiError } from "@searchsvc/shared/http";
import type { AuditEvent } from "@searchsvc/shared/types";

type Props = { searchParams: Promise<Record<string, string | string[] | undefined>> };

const ACTIONS = [
  "file.upload_started", "version.upload_started", "version.restore", "version.delete", "file.download",
  "file.delete", "share.grant", "share.revoke", "search", "ask", "admin.user_deactivated", "admin.user_active",
  "admin.user_purge", "admin.tenant_update", "admin.tenant_suspended", "admin.tenant_active",
];

export default async function AuditPage({ searchParams }: Props) {
  const params = await searchParams;
  const filters = {
    action: first(params.action) ?? "",
    actor: first(params.actor) ?? "",
    file_id: first(params.file_id) ?? "",
  };
  const page = await tryApi<{ events: AuditEvent[]; next_cursor: string | null }>("/v1/audit", {
    query: { ...filters, cursor: first(params.cursor), limit: 50 },
  });
  if (page instanceof ApiError) return <ErrorNotice error={page} />;
  const nextHref = page.next_cursor
    ? `/audit?${new URLSearchParams({ ...filters, cursor: page.next_cursor }).toString()}`
    : null;

  return (
    <>
      <header className="page-header">
        <h1>Audit log</h1>
        <form className="filters" method="get">
          <select name="action" defaultValue={filters.action}>
            <option value="">All actions</option>
            {ACTIONS.map((a) => (
              <option key={a} value={a}>{a}</option>
            ))}
          </select>
          <input name="actor" placeholder="Actor id" defaultValue={filters.actor} pattern="[A-Za-z0-9_:-]{0,80}" />
          <input name="file_id" placeholder="File id" defaultValue={filters.file_id} pattern="[0-9a-f]{0,32}" />
          <button>Filter</button>
        </form>
      </header>
      <table className="table">
        <thead>
          <tr>
            <th>When (UTC)</th>
            <th>Actor</th>
            <th>Action</th>
            <th>File</th>
            <th>Details</th>
          </tr>
        </thead>
        <tbody>
          {page.events.map((e) => (
            <tr key={e.id}>
              <td className="nowrap">{formatTime(e.at)}</td>
              <td><code>{e.actor}</code></td>
              <td>{e.action}</td>
              <td>{e.file_id ? <code title={e.file_id}>{e.file_id.slice(0, 8)}…</code> : "—"}</td>
              <td>
                {/* rendered as text: details may contain user-provided strings (search queries) */}
                <code className="details">{JSON.stringify(e.details)}</code>
                {e.trace_id ? <div className="muted small">trace {e.trace_id}</div> : null}
              </td>
            </tr>
          ))}
          {page.events.length === 0 ? (
            <tr>
              <td colSpan={5} className="muted">No events match.</td>
            </tr>
          ) : null}
        </tbody>
      </table>
      {nextHref ? <Link href={nextHref} className="pager">Older events →</Link> : null}
    </>
  );
}
