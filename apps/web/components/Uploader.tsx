"use client";

import { useRouter } from "next/navigation";
import { memo, useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";

import { storageLimits } from "@/app/actions";
import { SignInAgain } from "@/components/SignInAgain";
import { filesFromDrop } from "@/lib/dropped";
import { hashInWorker, uploadApi } from "@/lib/uploadClient";
import { formatBytes } from "@searchsvc/shared/format";
import {
  ACCEPT_ATTRIBUTE, IndexedDbResumeStore, MemoryResumeStore, UploadQueue, xhrTransport,
  type UploadItem, type UploadMode, type UploadState,
} from "@searchsvc/shared/upload";

const MAX_BYTES = Number(process.env.NEXT_PUBLIC_MAX_UPLOAD_BYTES ?? 104_857_600);
/** States that mean the file list on the server has changed. */
const SERVER_STATES: ReadonlySet<UploadState> = new Set(["processing", "ready", "rejected", "failed", "canceled"]);

type Props = {
  /** default: new files. For "upload a new version" pass the file id and the version the user is looking at. */
  mode?: UploadMode;
  compact?: boolean;
};

function useQueue(): UploadQueue {
  const remaining = useRef<number | null>(null);
  const queue = useMemo(
    () =>
      new UploadQueue({
        api: uploadApi,
        transport: xhrTransport,
        store: typeof indexedDB === "undefined" ? new MemoryResumeStore() : new IndexedDbResumeStore(),
        maxBytes: MAX_BYTES,
        remainingQuotaBytes: () => remaining.current,
        hash: hashInWorker,
      }),
    [],
  );
  useEffect(() => {
    void storageLimits().then((r) => {
      if (r.ok) remaining.current = r.data.remainingBytes;
    });
  }, []);
  return queue;
}

function useItems(queue: UploadQueue): UploadItem[] {
  const cache = useRef<UploadItem[]>([]);
  // Must be stable: React resubscribes whenever it changes, and queue.subscribe
  // emits a fresh list immediately, so an inline function loops forever (#185).
  const subscribe = useCallback(
    (onChange: () => void) =>
      queue.subscribe((items) => {
        cache.current = items;
        onChange();
      }),
    [queue],
  );
  return useSyncExternalStore(subscribe, () => cache.current, () => cache.current);
}

export function Uploader({ mode = { kind: "new" }, compact = false }: Props) {
  const queue = useQueue();
  const items = useItems(queue);
  const router = useRouter();
  const input = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);

  // refresh the server-rendered parts of the page whenever an upload the server
  // knows about changes state: it reaches processing, then ends ready, rejected,
  // canceled... (counts can't do this: processing → rejected leaves both at 0)
  const settled = items
    .filter((i) => i.fileId && SERVER_STATES.has(i.state))
    .map((i) => `${i.id}:${i.state}`)
    .join();
  // At most one refresh per 2 s (each re-renders the page and calls the API; a 1,000-file drop
  // changes state ~2,000 times): the first at once, then on a fixed deadline that later changes
  // don't push back, so the last change is always picked up.
  const lastRefresh = useRef(0);
  useEffect(() => {
    if (!settled) return;
    const t = setTimeout(() => {
      lastRefresh.current = Date.now();
      router.refresh();
    }, Math.max(0, lastRefresh.current + 2000 - Date.now()));
    return () => clearTimeout(t);
  }, [settled, router]);

  // warn before leaving while uploads would be lost (the picked files only live in this page)
  const busy = items.some((i) => ["queued", "hashing", "starting", "uploading", "completing", "paused"].includes(i.state));
  useEffect(() => {
    if (!busy) return;
    const onLeave = (e: BeforeUnloadEvent) => e.preventDefault();
    window.addEventListener("beforeunload", onLeave);
    return () => window.removeEventListener("beforeunload", onLeave);
  }, [busy]);

  const add = useCallback(
    (files: File[]) => {
      if (files.length === 0) return;
      queue.add(mode.kind === "version" ? files.slice(0, 1) : files, mode);
    },
    [queue, mode],
  );

  // paste files anywhere on the page
  useEffect(() => {
    const onPaste = (e: ClipboardEvent) => {
      const files = Array.from(e.clipboardData?.files ?? []);
      if (files.length) add(files);
    };
    window.addEventListener("paste", onPaste);
    return () => window.removeEventListener("paste", onPaste);
  }, [add]);

  const resume = useCallback(() => {
    queue.resumeAfterSignIn();
    router.refresh(); // server-rendered parts of the page use the new session too
  }, [queue, router]);
  const waiting = items.filter((i) => !["ready", "duplicate", "rejected", "failed", "canceled", "conflict"].includes(i.state)).length;

  return (
    <section className={compact ? "uploader compact" : "uploader"}>
      {queue.needsSignIn ? <SignInAgain waiting={waiting} onSignedIn={resume} /> : null}
      <div
        className={dragging ? "dropzone dragging" : "dropzone"}
        role="button"
        tabIndex={0}
        aria-label={mode.kind === "version" ? "Upload a new version" : "Upload files"}
        onClick={() => input.current?.click()}
        onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && input.current?.click()}
        onDragOver={(e) => {
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragging(false);
          filesFromDrop(e.dataTransfer).then(add, (err: unknown) => console.warn("couldn't read the dropped files", err));
        }}
      >
        <strong>{mode.kind === "version" ? "Drop the new version here" : "Drop files or folders here"}</strong>
        <span className="muted">
          or click to choose · PDF, Word, text, Markdown · up to {formatBytes(MAX_BYTES, 0)}
          {mode.kind === "new" ? " · you can also paste" : ""}
        </span>
        <input
          ref={input}
          type="file"
          hidden
          multiple={mode.kind === "new"}
          accept={ACCEPT_ATTRIBUTE}
          onChange={(e) => {
            add(Array.from(e.target.files ?? []));
            e.target.value = "";
          }}
        />
      </div>

      {items.length > 0 ? (
        <ul className="upload-list" aria-live="polite">
          {items.map((item) => (
            <UploadRow key={item.id} item={item} queue={queue} />
          ))}
        </ul>
      ) : null}
      {items.some((i) => i.state === "ready" || i.state === "duplicate" || i.state === "canceled") ? (
        <button className="link" onClick={() => queue.clearFinished()}>Clear finished</button>
      ) : null}
    </section>
  );
}

function progressOf(item: UploadItem): number {
  if (item.state === "hashing") return item.hashProgress * 0.05;
  if (item.state === "uploading" || item.state === "starting") return 0.05 + 0.85 * (item.uploadedBytes / Math.max(1, item.size));
  if (item.state === "completing") return 0.9;
  if (item.state === "processing") return 0.95;
  return 1;
}

// memo: the queue reuses an unchanged item's snapshot, so only rows that changed re-render
const UploadRow = memo(function UploadRow({ item, queue }: { item: UploadItem; queue: UploadQueue }) {
  const pct = Math.round(progressOf(item) * 100);
  const tone =
    item.state === "ready" ? "ok"
      : ["failed", "rejected", "conflict"].includes(item.state) ? "error"
        : item.state === "duplicate" || item.state === "canceled" ? "muted"
          : item.state === "paused" ? "paused" : "busy";
  const cancellable = ["queued", "hashing", "starting", "uploading", "completing", "paused"].includes(item.state);
  return (
    <li className={`upload-row ${tone}`}>
      <div className="upload-name">
        {item.fileId && (item.state === "ready" || item.state === "duplicate") ? (
          <a href={`/files/${item.fileId}`}>{item.name}</a>
        ) : (
          item.name
        )}
        <span className="muted small"> · {formatBytes(item.size)}</span>
      </div>
      <div className="upload-status">
        <span>{item.message}</span>
        {tone === "busy" ? (
          <progress max={100} value={pct} aria-label={`${item.name} ${pct}%`} />
        ) : null}
      </div>
      <div className="upload-actions">
        {cancellable ? <button onClick={() => void queue.cancel(item.id)}>Cancel</button> : null}
        {item.state === "failed" && item.retryable ? <button onClick={() => queue.retry(item.id)}>Retry</button> : null}
        {item.state === "conflict" ? (
          <>
            {item.fileId ? <a href={`/files/${item.fileId}`}>See latest</a> : null}
            <button onClick={() => queue.retry(item.id, { force: true })}>Upload anyway</button>
          </>
        ) : null}
        {!cancellable ? <button className="link" aria-label="Remove" onClick={() => queue.remove(item.id)}>✕</button> : null}
      </div>
    </li>
  );
});
