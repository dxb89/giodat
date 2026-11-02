import Link from "next/link";

import { deleteFile, deleteVersion, restoreVersion, revokeShare } from "@/app/actions";
import { ConfirmButton, DownloadButton, ShareForm } from "@/components/FileActions";
import { Uploader } from "@/components/Uploader";
import { ErrorNotice, StatusBadge, typeLabel } from "@/components/ui";
import { tryApi } from "@/lib/api";
import { first, formatBytes, formatTime, relativeTime } from "@searchsvc/shared/format";
import { ApiError } from "@searchsvc/shared/http";
import type { AuditEvent, FileItem, FileVersion, ShareEntry } from "@searchsvc/shared/types";
import { FAILED_SERVER, reasonMessage } from "@searchsvc/shared/upload";

type Props = {
  params: Promise<{ id: string }>;
  searchParams: Promise<Record<string, string | string[] | undefined>>;
};

const ACTION_LABELS: Record<string, string> = {
  "file.upload_started": "uploaded the file",
  "version.upload_started": "uploaded a new version",
  "version.restore": "restored a version",
  "version.delete": "deleted a version",
  "file.download": "downloaded",
  "share.grant": "shared",
  "share.revoke": "removed access",
  "upload.cancel": "canceled an upload",
  "file.upload_resumed": "resumed an upload",
};

export default async function FilePage({ params, searchParams }: Props) {
  const { id } = await params;
  const page = first((await searchParams).page);
  const fid = encodeURIComponent(id);
  const file = await tryApi<FileItem & { role: string }>(`/v1/uploads/${fid}`);
  if (file instanceof ApiError) return <ErrorNotice error={file} />;
  const isOwner = file.role === "owner";
  const canWrite = isOwner || file.role === "editor";

  const [versions, shares, activity] = await Promise.all([
    canWrite ? tryApi<{ versions: FileVersion[]; current_version: number | null }>(`/v1/files/${fid}/versions`) : null,
    isOwner ? tryApi<{ shares: ShareEntry[] }>(`/v1/files/${fid}/shares`) : null,
    canWrite ? tryApi<{ events: AuditEvent[] }>(`/v1/files/${fid}/activity`, { query: { limit: 20 } }) : null,
  ]);
  const failedLatest = FAILED_SERVER.has(file.status);

  return (
    <>
      <p><Link href={isOwner ? "/files" : "/shared"}>← Back</Link></p>
      <header className="page-header">
        <div>
          <h1>{file.filename} <StatusBadge file={file} /></h1>
          <p className="muted">
            {typeLabel(file.mime)} · {formatBytes(file.size)}
            {file.current_version ? ` · version ${file.current_version}` : ""} · your access: {file.role}
            {page ? ` · cited on page ${page}` : ""}
          </p>
        </div>
        {file.current_version ? <DownloadButton fileId={id} /> : null}
      </header>

      {failedLatest ? (
        <p className="notice error">
          {file.current_version ? `Version ${file.version}: ` : ""}
          {reasonMessage(file.reason_code, file.reason)}
        </p>
      ) : null}

      {canWrite && file.current_version ? (
        <section className="card">
          <h2>Upload a new version</h2>
          <Uploader compact mode={{ kind: "version", fileId: id, ifMatch: file.version }} />
        </section>
      ) : null}

      {versions && !(versions instanceof ApiError) ? (
        <section className="card">
          <h2>Versions</h2>
          <table className="table">
            <thead>
              <tr><th>Version</th><th>By</th><th>When</th><th>Size</th><th>Status</th><th aria-label="Actions" /></tr>
            </thead>
            <tbody>
              {versions.versions.map((v) => (
                <tr key={v.version}>
                  <td>
                    v{v.version} {v.current ? <span className="badge ok">current</span> : null}
                    {v.comment ? <div className="muted small">{v.comment}</div> : null}
                  </td>
                  <td>{v.uploaded_by}</td>
                  <td className="nowrap" title={formatTime(v.created_at)}>{relativeTime(v.created_at)}</td>
                  <td className="nowrap">{formatBytes(v.size)}</td>
                  <td>
                    {v.status === "indexed" ? "ready" : v.status === "deleted" ? reasonMessage(v.reason_code) : v.status}
                  </td>
                  <td className="actions">
                    {v.status === "indexed" ? <DownloadButton fileId={id} version={v.version} label="Download" /> : null}
                    {v.status === "indexed" && !v.current ? (
                      <form action={restoreVersion.bind(null, id, v.version)}><button>Restore</button></form>
                    ) : null}
                    {isOwner && !v.current && v.status !== "deleted" ? (
                      <ConfirmButton action={deleteVersion.bind(null, id, v.version)} label="Delete"
                        confirm={`Delete version ${v.version}? This can't be undone.`} />
                    ) : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      ) : null}

      {shares && !(shares instanceof ApiError) ? (
        <section className="card">
          <h2>Sharing</h2>
          <ShareForm fileId={id} />
          <p className="muted small">People must have signed in once before you can share with them.</p>
          <ul className="share-list">
            {shares.shares.map((s) => (
              <li key={s.user_id}>
                <span>{s.display_name || s.email || s.user_id}</span>
                <span className="muted small"> {s.email} · {s.role === "editor" ? "can edit" : "can view"}</span>
                <form action={revokeShare.bind(null, id, s.user_id)}><button className="link">Remove</button></form>
              </li>
            ))}
            {shares.shares.length === 0 ? <li className="muted">Only you have access.</li> : null}
          </ul>
        </section>
      ) : null}

      {activity && !(activity instanceof ApiError) ? (
        <section className="card">
          <h2>Activity</h2>
          <ul className="activity">
            {activity.events.map((e) => (
              <li key={e.id}>
                <strong>{e.actor}</strong> {ACTION_LABELS[e.action] ?? e.action}
                {typeof e.details.version === "number" ? ` (v${e.details.version})` : ""}
                <span className="muted small"> · {relativeTime(e.at)}</span>
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {isOwner ? (
        <section className="card danger-zone">
          <h2>Delete file</h2>
          <p className="muted">Deletes every version and removes it from search for everyone it's shared with.</p>
          <ConfirmButton action={deleteFile.bind(null, id)} label="Delete file"
            confirm={`Delete "${file.filename}" and all its versions? This can't be undone.`} />
        </section>
      ) : null}
    </>
  );
}
