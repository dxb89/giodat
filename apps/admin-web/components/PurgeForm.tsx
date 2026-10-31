"use client";

import { useActionState } from "react";

import { purgeUser, type ActionResult } from "@/app/actions";

export function PurgeForm({ userId }: { userId: string }) {
  const [state, action, pending] = useActionState<ActionResult, FormData>(purgeUser, null);
  return (
    <details className="danger-zone">
      <summary>Purge…</summary>
      <form action={action}>
        <p>
          Deactivates <code>{userId}</code>, deletes every file they own (all versions) and revokes files shared
          with them. This can't be undone.
        </p>
        <input type="hidden" name="user_id" value={userId} />
        <label>
          Type <code>{userId}</code> to confirm
          <input name="confirm" autoComplete="off" required />
        </label>
        <button className="danger" disabled={pending}>
          {pending ? "Purging…" : "Purge user"}
        </button>
        {state ? <p className={state.ok ? "ok" : "error"}>{state.message}</p> : null}
      </form>
    </details>
  );
}
