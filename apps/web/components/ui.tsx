import Link from "next/link";

import { formatBytes, relativeTime } from "@searchsvc/shared/format";
import type { ApiError } from "@searchsvc/shared/http";
import type { FileItem } from "@searchsvc/shared/types";
import { statusBadge, type Badge, type BadgeFile } from "@/lib/statusBadge";

const TYPE_LABELS: Record<string, string> = {
  "application/pdf": "PDF",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "Word",
  "text/plain": "Text",
  "text/markdown": "Markdown",
};

export function typeLabel(mime: string): string {
  return TYPE_LABELS[mime] ?? mime;
}

function BadgeLabel({ badge }: { badge: Badge }) {
  return <span className={`badge ${badge.tone}`} title={badge.title}>{badge.text}</span>;
}

export function StatusBadge({ file }: { file: BadgeFile }) {
  return <BadgeLabel badge={statusBadge(file)} />;
}

export function FileTable({ files, showOwner = false }: { files: FileItem[]; showOwner?: boolean }) {
  if (files.length === 0) return <p className="muted">No files yet.</p>;
  return (
    <table className="table">
      <thead>
        <tr>
          <th>Name</th>
          <th>Type</th>
          <th>Size</th>
          <th>Status</th>
          {showOwner ? <th>Owner</th> : null}
          <th>Updated</th>
        </tr>
      </thead>
      <tbody>
        {files.map((f) => {
          const badge = statusBadge(f);
          return (
          <tr key={f.file_id}>
            <td>
              <Link href={`/files/${f.file_id}`}>{f.filename}</Link>
              {f.version > 1 ? <span className="muted small"> · v{f.current_version ?? f.version}</span> : null}
            </td>
            <td>{typeLabel(f.mime)}</td>
            <td className="nowrap">{formatBytes(f.size)}</td>
            <td>
              <BadgeLabel badge={badge} />
              {/* the reason, for every failed row (the badge decides what counts as failed) */}
              {badge.title ? <div className="muted small">{badge.title}</div> : null}
            </td>
            {showOwner ? (
              <td>
                {f.owner_id} <span className="muted small">({f.role})</span>
              </td>
            ) : null}
            <td className="nowrap">{relativeTime(f.updated_at)}</td>
          </tr>
          );
        })}
      </tbody>
    </table>
  );
}

export function ErrorNotice({ error }: { error: ApiError }) {
  return (
    <div className="notice error">
      {error.status === 404 ? "Not found, or you don't have access." : error.message}
    </div>
  );
}

export { formatBytes };
