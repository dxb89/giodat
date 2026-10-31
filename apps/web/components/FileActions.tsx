"use client";

import { useActionState, useState, useTransition } from "react";

import { downloadUrl, shareFile, type FormState } from "@/app/actions";

export function DownloadButton({ fileId, version, label = "Download" }: { fileId: string; version?: number; label?: string }) {
  const [pending, start] = useTransition();
  const [error, setError] = useState<string | null>(null);
  return (
    <span>
      <button
        className="primary"
        disabled={pending}
        onClick={() =>
          start(async () => {
            setError(null);
            const r = await downloadUrl(fileId, version);
            // short-lived URL on the separate download origin (attachment-only)
            if (r.ok) window.location.assign(r.data.url);
            else setError(r.message);
          })
        }
      >
        {pending ? "Preparing…" : label}
      </button>
      {error ? <span className="error small"> {error}</span> : null}
    </span>
  );
}

export function ShareForm({ fileId }: { fileId: string }) {
  const [state, action, pending] = useActionState<FormState, FormData>(shareFile, null);
  return (
    <form action={action} className="inline-form">
      <input type="hidden" name="file_id" value={fileId} />
      <input name="email" type="email" placeholder="colleague@company.com" required aria-label="Email" />
      <select name="role" defaultValue="viewer" aria-label="Access">
        <option value="viewer">Can view</option>
        <option value="editor">Can edit</option>
      </select>
      <button disabled={pending}>{pending ? "Sharing…" : "Share"}</button>
      {state ? <span className={state.ok ? "ok small" : "error small"}>{state.message}</span> : null}
    </form>
  );
}

export function ConfirmButton({ action, label, confirm, danger = true }: {
  action: () => Promise<void>; label: string; confirm: string; danger?: boolean;
}) {
  const [pending, start] = useTransition();
  return (
    <button
      className={danger ? "danger" : undefined}
      disabled={pending}
      onClick={() => {
        if (window.confirm(confirm)) start(() => action());
      }}
    >
      {pending ? "Working…" : label}
    </button>
  );
}
