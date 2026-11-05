import Link from "next/link";

import { formatBytes, relativeTime } from "@searchsvc/shared/format";
import type { ApiError } from "@searchsvc/shared/http";
import type { FileItem } from "@searchsvc/shared/types";
import { FAILED_SERVER, processingLabel, reasonMessage } from "@searchsvc/shared/upload";

const TYPE_LABELS: Record<string, string> = {
  "application/pdf": "PDF",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "Word",
  "text/plain": "Text",
  "text/markdown": "Markdown",
};

export function typeLabel(mime: string): string {
  return TYPE_LABELS[mime] ?? mime;
}

export function StatusBadge({ file }: {
  file: Pick<FileItem, "status" | "reason_code" | "reason" | "current_version" | "version" | "delayed">;
}) {
  if (file.status === "indexed") return <span className="badge ok">Ready</span>;
  if (FAILED_SERVER.has(file.status)) {
    const msg = reasonMessage(file.reason_code, file.reason);
    // a failed *new version* doesn't make the file unusable
    return (
      <span className="badge error" title={msg}>
        {file.current_version ? `v${file.version} failed` : "Failed"}
      </span>
    );
  }
  return <span className="badge busy">{processingLabel(file.status, file.delayed ?? false)}</span>;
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
        {files.map((f) => (
          <tr key={f.file_id}>
            <td>
              <Link href={`/files/${f.file_id}`}>{f.filename}</Link>
              {f.version > 1 ? <span className="muted small"> · v{f.current_version ?? f.version}</span> : null}
            </td>
            <td>{typeLabel(f.mime)}</td>
            <td className="nowrap">{formatBytes(f.size)}</td>
            <td>
              <StatusBadge file={f} />
              {FAILED_SERVER.has(f.status) ? (
                <div className="muted small">{reasonMessage(f.reason_code, f.reason)}</div>
              ) : null}
            </td>
            {showOwner ? (
              <td>
                {f.owner_id} <span className="muted small">({f.role})</span>
              </td>
            ) : null}
            <td className="nowrap">{relativeTime(f.updated_at)}</td>
          </tr>
        ))}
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
