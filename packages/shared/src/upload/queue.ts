// Upload queue: everything between "the user dropped files" and "the files
// are searchable". Framework-free; the React layer subscribes to snapshots.
//
//   queued → hashing → starting → uploading → completing → processing → ready
//                         │            │            │             └→ rejected
//                         ├→ duplicate │            └→ rejected (part sizes)
//                         └→ conflict  └→ failed (retry possible) / canceled
//
// Guarantees: one idempotency key per item (retries never create duplicates);
// per-part retries with backoff; expired presigned URLs are re-signed via the
// status endpoint; interrupted uploads resume (only missing parts are sent);
// all processing items are polled with ONE batch request.
import { ApiError } from "../http.ts";

import type { FileBody, InitMeta, UploadApi, UploadInstructions } from "./api.ts";
import { isSessionExpired } from "./api.ts";
import { processingLabel, reasonMessage } from "./errors.ts";
import { sha256Hex } from "./hash.ts";
import { MemoryResumeStore, type ResumeStore } from "./store.ts";
import { TransportError, type Transport } from "./transport.ts";
import { fingerprint, validateFile } from "./validate.ts";

export type UploadState =
  | "queued" | "hashing" | "starting" | "uploading" | "completing" | "processing"
  | "ready" | "duplicate" | "rejected" | "failed" | "canceled" | "conflict"
  /** login expired; continues after `resumeAfterSignIn()` */
  | "paused";

export const TERMINAL_STATES: ReadonlySet<UploadState> = new Set([
  "ready", "duplicate", "rejected", "failed", "canceled", "conflict",
]);
const ACTIVE_STATES: ReadonlySet<UploadState> = new Set(["hashing", "starting", "uploading", "completing"]);
/** Server statuses that mean a version failed (shared by the queue and the UI). */
export const FAILED_SERVER: ReadonlySet<string> = new Set(["rejected", "failed", "expired"]);
/** Max ids per GET /v1/uploads?ids= (server limit). */
export const STATUS_BATCH = 100;

export type UploadMode = { kind: "new"; comment?: string } | { kind: "version"; fileId: string; ifMatch?: number; comment?: string };

export type LocalFile = Blob & { name: string; lastModified?: number };

export type UploadItem = {
  readonly id: string;
  readonly name: string;
  readonly size: number;
  readonly mode: UploadMode;
  readonly state: UploadState;
  readonly uploadedBytes: number;
  readonly hashProgress: number;
  readonly fileId?: string;
  readonly version?: number;
  readonly serverStatus?: string;
  readonly reasonCode?: string | null;
  /** user-facing text for the current state (progress label, error, …) */
  readonly message?: string;
  readonly retryable: boolean;
};

export type QueueOptions = {
  api: UploadApi;
  transport: Transport;
  store?: ResumeStore;
  maxBytes: number;
  remainingQuotaBytes?: () => number | null | undefined;
  fileConcurrency?: number;
  partConcurrency?: number;
  maxRetries?: number;
  backoffMs?: number;
  pollIntervalMs?: number;
  maxPollIntervalMs?: number;
  hash?: (file: Blob, onProgress: (f: number) => void) => Promise<string>;
  sleep?: (ms: number) => Promise<void>;
  newId?: () => string;
  /** Progress-only changes are batched into one emit per this many ms (state changes emit at once). */
  progressEmitMs?: number;
};

type Item = {
  -readonly [K in keyof UploadItem]: UploadItem[K];
} & { file: LocalFile; idempotencyKey: string; sha256?: string; abort?: AbortController; canceled: boolean; snap?: UploadItem };

class Canceled extends Error {}

const defaultSleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

export class UploadQueue {
  private readonly o: Required<Omit<QueueOptions, "remainingQuotaBytes">> & Pick<QueueOptions, "remainingQuotaBytes">;
  private readonly items = new Map<string, Item>();
  private readonly listeners = new Set<(items: UploadItem[]) => void>();
  private active = 0;
  private polling = false;
  private sessionExpired = false;
  private pollWake?: () => void;
  private emitTimer?: ReturnType<typeof setTimeout>;

  constructor(opts: QueueOptions) {
    this.o = {
      store: new MemoryResumeStore(),
      fileConcurrency: 3,
      partConcurrency: 4,
      maxRetries: 4,
      backoffMs: 500,
      pollIntervalMs: 1500,
      maxPollIntervalMs: 10_000,
      hash: sha256Hex,
      sleep: defaultSleep,
      newId: () => crypto.randomUUID(),
      progressEmitMs: 100,
      ...opts,
    };
  }

  /** True while the login is expired: uploads are paused and status polling
   *  stopped. Sign in again (without leaving the page), then call
   *  `resumeAfterSignIn()`. */
  get needsSignIn(): boolean {
    return this.sessionExpired;
  }

  /** Continue everything that stopped because the login expired. */
  resumeAfterSignIn(): void {
    if (!this.sessionExpired) return;
    this.sessionExpired = false;
    for (const item of this.items.values()) {
      if (item.state === "paused") this.set(item, { state: "queued", message: "Waiting…", retryable: false });
    }
    this.emit();
    this.pump();
    if ([...this.items.values()].some((i) => i.state === "processing")) this.startPolling();
  }

  // ------------------------------------------------------------------ public API
  add(files: LocalFile[], mode: UploadMode = { kind: "new" }): UploadItem[] {
    const added = files.map((file) => {
      const item: Item = {
        id: this.o.newId(), name: file.name, size: file.size, mode, state: "queued", uploadedBytes: 0,
        hashProgress: 0, retryable: false, file, idempotencyKey: this.o.newId(), canceled: false,
        message: "Waiting…",
      };
      this.items.set(item.id, item);
      return item;
    });
    this.emit();
    this.pump();
    return added.map((i) => this.snapshot(i));
  }

  list(): UploadItem[] {
    return [...this.items.values()].map((i) => this.snapshot(i));
  }

  subscribe(fn: (items: UploadItem[]) => void): () => void {
    this.listeners.add(fn);
    fn(this.list());
    return () => this.listeners.delete(fn);
  }

  /** Cancel an upload that hasn't finished transferring. Returns false once
   *  the server is processing it (that can't be undone from here). */
  async cancel(id: string): Promise<boolean> {
    const item = this.items.get(id);
    if (!item || TERMINAL_STATES.has(item.state) || item.state === "processing") return false;
    item.canceled = true;
    item.abort?.abort();
    if (item.fileId && item.state !== "queued") {
      try {
        await this.o.api.cancel(item.fileId);
      } catch (err) {
        if (err instanceof ApiError && err.code === "not_pending") {
          // complete() won the race: the server is processing the file, so keep tracking it
          item.canceled = false;
          if (!TERMINAL_STATES.has(item.state)) this.toProcessing(item, item.serverStatus ?? "pending");
          return false;
        }
        // otherwise already expired/gone server-side: nothing else to do
      }
    }
    if (item.sha256) await this.o.store.delete(this.resumeKey(item));
    this.set(item, { state: "canceled", message: "Canceled", retryable: false });
    return true;
  }

  /** Retry a failed item (resumes where it left off). `force` drops the
   *  If-Match of a version upload that hit a conflict ("upload anyway"). */
  retry(id: string, opts: { force?: boolean } = {}): boolean {
    const item = this.items.get(id);
    if (!item || !(item.state === "failed" || item.state === "conflict" || item.state === "paused")) return false;
    if (item.state === "conflict" && !opts.force) return false;
    if (opts.force && item.mode.kind === "version") item.mode = { ...item.mode, ifMatch: undefined };
    item.canceled = false;
    this.set(item, { state: "queued", message: "Waiting…", retryable: false, uploadedBytes: 0 });
    this.pump();
    return true;
  }

  remove(id: string): void {
    const item = this.items.get(id);
    if (item && (TERMINAL_STATES.has(item.state) || item.state === "processing")) {
      this.items.delete(id);
      this.emit();
    }
  }

  clearFinished(): void {
    for (const [id, item] of this.items) if (TERMINAL_STATES.has(item.state)) this.items.delete(id);
    this.emit();
  }

  /** Resolves when every item has reached a terminal state. */
  idle(): Promise<void> {
    return new Promise((resolve) => {
      const check = (items: UploadItem[]) => {
        if (items.every((i) => TERMINAL_STATES.has(i.state))) {
          queueMicrotask(() => unsub());
          resolve();
        }
      };
      const unsub = this.subscribe(check);
    });
  }

  // ------------------------------------------------------------------ scheduling
  private pump(): void {
    if (this.sessionExpired) return; // every API call would fail; wait for sign-in
    for (const item of this.items.values()) {
      if (this.active >= this.o.fileConcurrency) break;
      if (item.state !== "queued") continue;
      this.active += 1;
      item.abort = new AbortController();
      this.run(item)
        .catch((err) => this.fail(item, err))
        .finally(() => {
          this.active -= 1;
          this.pump();
        });
    }
  }

  private async run(item: Item): Promise<void> {
    const check = validateFile(item.file, {
      maxBytes: this.o.maxBytes,
      remainingQuotaBytes: this.o.remainingQuotaBytes?.() ?? null,
    });
    if (!check.ok) {
      this.set(item, { state: "failed", message: check.error, retryable: false });
      return;
    }

    this.set(item, { state: "hashing", message: "Preparing…" });
    item.sha256 ??= await this.o.hash(item.file, (p) => this.set(item, { hashProgress: p }));
    this.guard(item);

    this.set(item, { state: "starting", message: "Starting…" });
    const meta: InitMeta = { filename: item.name, size: item.size, mime: check.mime, sha256: item.sha256 };
    if (item.mode.comment) meta.comment = item.mode.comment;
    const body = await this.startOrResume(item, meta);
    if (!body) return; // terminal state already set
    this.guard(item);

    this.set(item, { state: "uploading", message: "Uploading…", fileId: body.file_id, version: body.version });
    await this.transfer(item, body);
    this.guard(item);

    this.set(item, { state: "completing", message: "Finishing…" });
    const done = await this.completeWithRetry(item);
    if (done.status === "rejected") {
      await this.o.store.delete(this.resumeKey(item));
      this.set(item, { state: "rejected", reasonCode: done.reason_code, message: reasonMessage(done.reason_code, done.reason) });
      return;
    }
    this.toProcessing(item, done.status);
  }

  // ------------------------------------------------------------------ start / resume
  private resumeKey(item: Item): string {
    return `${fingerprint(item.file)}:${item.sha256}:${item.mode.kind === "version" ? item.mode.fileId : "new"}`;
  }

  private async startOrResume(item: Item, meta: InitMeta): Promise<FileBody | null> {
    const key = this.resumeKey(item);
    const saved = await this.o.store.get(key);
    let body: FileBody | null = null;
    if (saved) {
      try {
        const st = await this.o.api.status(saved.fileId);
        if (st.version === saved.version) body = st; // still our upload
      } catch (err) {
        if (!(err instanceof ApiError && (err.status === 404 || err.status === 403))) throw err;
      }
      if (!body) await this.o.store.delete(key);
    }

    if (!body) {
      try {
        body = item.mode.kind === "new"
          ? await this.o.api.init(meta, item.idempotencyKey)
          : await this.o.api.newVersion(item.mode.fileId, meta, item.idempotencyKey, item.mode.ifMatch);
      } catch (err) {
        if (err instanceof ApiError && err.code === "version_conflict") {
          // fileId: the UI links to the file so the user can see the newer version
          const fileId = item.mode.kind === "version" ? item.mode.fileId : item.fileId;
          this.set(item, { state: "conflict", fileId, message: err.message, retryable: true });
          return null;
        }
        throw err;
      }
    }

    if (body.deduplicated || body.unchanged) {
      this.set(item, {
        state: "duplicate", fileId: body.file_id, version: body.version, retryable: false,
        message: body.unchanged ? "Identical to the current version" : "Already uploaded",
      });
      return null;
    }
    if (body.status !== "pending") {
      // resumed after the bytes were already completed: just follow processing
      this.set(item, { fileId: body.file_id, version: body.version });
      this.toProcessing(item, body.status);
      return null;
    }
    if (!body.upload) throw new ApiError(409, "not_resumable", "This upload can no longer be resumed.");
    await this.o.store.put(key, { fileId: body.file_id, version: body.version, sha256: item.sha256!, savedAt: Date.now() });
    return body;
  }

  // ------------------------------------------------------------------ transfer
  private async transfer(item: Item, body: FileBody): Promise<void> {
    const up = body.upload!;
    if (up.type === "multipart") return this.transferMultipart(item, up, body.uploaded_parts ?? []);

    let current: UploadInstructions = up;
    await this.withRetry(item, async () => {
      const opts = { signal: item.abort!.signal, onProgress: (loaded: number) => this.set(item, { uploadedBytes: loaded }) };
      if (current.type === "single" && current.method === "POST") {
        await this.o.transport.postForm(current.url, current.fields, item.file, opts);
      } else if (current.type === "single") {
        await this.o.transport.put(current.url, item.file, current.headers, opts);
      }
    }, async () => {
      current = (await this.o.api.status(item.fileId!)).upload ?? current;  // re-sign
    });
    this.set(item, { uploadedBytes: item.size });
  }

  private async transferMultipart(item: Item, up: Extract<UploadInstructions, { type: "multipart" }>,
    alreadyUploaded: number[]): Promise<void> {
    const partSize = up.part_size;
    const sizeOf = (n: number) => Math.min(item.size, n * partSize) - (n - 1) * partSize;
    const urls = new Map(up.parts.map((p) => [p.n, p.url]));
    const todo = up.parts.map((p) => p.n).filter((n) => !alreadyUploaded.includes(n));
    let doneBytes = alreadyUploaded.reduce((acc, n) => acc + sizeOf(n), 0);
    const inflight = new Map<number, number>();
    const report = () => {
      let sum = doneBytes;
      for (const v of inflight.values()) sum += v;
      this.set(item, { uploadedBytes: sum });
    };
    report();

    let refreshing: Promise<void> | null = null;
    const refresh = () =>
      (refreshing ??= (async () => {
        const st = await this.o.api.status(item.fileId!);
        if (st.upload?.type === "multipart") for (const p of st.upload.parts) urls.set(p.n, p.url);
      })().finally(() => {
        refreshing = null;
      }));

    const worker = async () => {
      for (let n = todo.shift(); n !== undefined; n = todo.shift()) {
        const part = n;
        const blob = item.file.slice((part - 1) * partSize, (part - 1) * partSize + sizeOf(part));
        await this.withRetry(item, async () => {
          inflight.set(part, 0);
          await this.o.transport.put(urls.get(part)!, blob, {}, {
            signal: item.abort!.signal,
            onProgress: (loaded) => {
              inflight.set(part, loaded);
              report();
            },
          });
        }, refresh);
        inflight.delete(part);
        doneBytes += sizeOf(part);
        report();
      }
    };
    await Promise.all(Array.from({ length: Math.min(this.o.partConcurrency, todo.length) }, worker));
  }

  /** Retries retryable transport errors with exponential backoff; on an
   *  expired presigned URL, calls `refresh` (re-sign) and tries again. */
  private async withRetry(item: Item, fn: () => Promise<void>, refresh: () => Promise<void>): Promise<void> {
    for (let attempt = 0; ; attempt++) {
      this.guard(item);
      try {
        return await fn();
      } catch (err) {
        if (item.canceled) throw new Canceled();
        if (!(err instanceof TransportError)) throw err;
        if (attempt >= this.o.maxRetries) throw err;
        if (err.expired) {
          await refresh();
          continue;
        }
        if (!err.retryable) throw err;
        await this.o.sleep(this.o.backoffMs * 2 ** attempt);
      }
    }
  }

  private async completeWithRetry(item: Item): Promise<FileBody> {
    for (let attempt = 0; ; attempt++) {
      try {
        return await this.o.api.complete(item.fileId!);
      } catch (err) {
        // storage can be briefly behind right after the last byte (eventual consistency)
        const notYet = err instanceof ApiError && err.code === "not_uploaded";
        const transient = err instanceof ApiError && (err.status >= 500 || err.status === 429);
        if (!(notYet || transient) || attempt >= this.o.maxRetries) throw err;
        await this.o.sleep(this.o.backoffMs * 2 ** attempt);
      }
    }
  }

  // ------------------------------------------------------------------ processing (batched polling)
  private toProcessing(item: Item, serverStatus: string): void {
    this.set(item, { state: "processing", serverStatus, message: processingLabel(serverStatus), retryable: false });
    this.startPolling();
  }

  private startPolling(): void {
    this.pollWake?.();
    if (this.polling) return;
    this.polling = true;
    void this.pollLoop().finally(() => {
      this.polling = false;
    });
  }

  private async pollLoop(): Promise<void> {
    let interval = this.o.pollIntervalMs;
    for (;;) {
      const waiting = [...this.items.values()].filter((i) => i.state === "processing" && i.fileId);
      if (waiting.length === 0) return;
      await Promise.race([this.o.sleep(interval), new Promise<void>((r) => (this.pollWake = r))]);
      let changed = false;
      try {
        // Every waiting file, every tick: the API takes at most 100 ids per call
        // (a folder drop can queue 1000 files).
        const ids = [...new Set(waiting.map((i) => i.fileId!))];
        const files: FileBody[] = [];
        const missing: string[] = [];
        for (let i = 0; i < ids.length; i += STATUS_BATCH) {
          const page = await this.o.api.batchStatus(ids.slice(i, i + STATUS_BATCH));
          files.push(...page.files);
          missing.push(...page.missing);
        }
        const byId = new Map(files.map((f) => [f.file_id, f]));
        for (const item of waiting) {
          if (item.state !== "processing") continue;
          if (missing.includes(item.fileId!)) {
            this.set(item, { state: "failed", message: "This file is no longer available.", retryable: false });
            changed = true;
            continue;
          }
          const f = byId.get(item.fileId!);
          if (!f) continue;
          changed = this.applyStatus(item, f) || changed;
        }
      } catch (err) {
        if (isSessionExpired(err)) {
          this.expireSession(); // stop polling; resumeAfterSignIn() restarts it
          return;
        }
        changed = false; // transient: back off and try again
      }
      interval = changed ? this.o.pollIntervalMs : Math.min(this.o.maxPollIntervalMs, Math.round(interval * 1.5));
    }
  }

  private applyStatus(item: Item, f: FileBody): boolean {
    const mine = item.version ?? 1;
    if (f.current_version !== null && f.current_version >= mine) {
      void this.o.store.delete(this.resumeKey(item));
      this.set(item, { state: "ready", serverStatus: "indexed", message: "Ready" });
      return true;
    }
    if (f.version === mine && FAILED_SERVER.has(f.status)) {
      void this.o.store.delete(this.resumeKey(item));
      this.set(item, { state: "rejected", serverStatus: f.status, reasonCode: f.reason_code,
        message: reasonMessage(f.reason_code, f.reason) });
      return true;
    }
    if (f.version === mine && f.status === "deleted") {
      this.set(item, { state: "canceled", serverStatus: f.status, message: reasonMessage(f.reason_code) });
      return true;
    }
    // the status moved on, or it didn't but the file is now taking longer than usual
    const message = processingLabel(f.status, f.delayed ?? false);
    if (f.version === mine && (f.status !== item.serverStatus || message !== item.message)) {
      this.set(item, { serverStatus: f.status, message });
      return true;
    }
    return false;
  }

  // ------------------------------------------------------------------ state helpers
  private guard(item: Item): void {
    if (item.canceled) throw new Canceled();
  }

  private expireSession(): void {
    if (this.sessionExpired) return;
    this.sessionExpired = true;
    this.emit();
  }

  private fail(item: Item, err: unknown): void {
    if (err instanceof Canceled || item.canceled) return;
    if (isSessionExpired(err)) {
      // Not a failure: everything needed to continue is kept (resume store,
      // idempotency key, hash), and the server resumes the pending upload.
      this.set(item, { state: "paused", message: "Paused: sign in again to continue", retryable: true });
      this.expireSession();
      return;
    }
    let message = "Upload failed. Check your connection and try again.";
    let retryable = true;
    if (err instanceof ApiError) {
      message = err.message;
      retryable = err.status >= 500 || err.status === 429 || err.code === "unreachable";
      if (err.code === "quota_exceeded") message = "Your organisation is out of storage.";
    } else if (err instanceof TransportError) {
      retryable = err.retryable || err.expired;
    }
    this.set(item, { state: "failed", message, retryable });
  }

  private set(item: Item, changes: Partial<Item>): void {
    if (item.canceled && changes.state && changes.state !== "canceled") return;
    Object.assign(item, changes);
    item.snap = undefined;
    if (changes.state && !ACTIVE_STATES.has(changes.state) && changes.state !== "queued") item.abort = undefined;
    const progressOnly = Object.keys(changes).every((k) => k === "uploadedBytes" || k === "hashProgress");
    if (!progressOnly) this.emit();
    else this.emitTimer ??= setTimeout(() => this.emit(), this.o.progressEmitMs);
  }

  /** Cached until the item changes, so unchanged rows keep the same object (React.memo skips them). */
  private snapshot(i: Item): UploadItem {
    return (i.snap ??= Object.freeze({
      id: i.id, name: i.name, size: i.size, mode: i.mode, state: i.state, uploadedBytes: i.uploadedBytes,
      hashProgress: i.hashProgress, fileId: i.fileId, version: i.version, serverStatus: i.serverStatus,
      reasonCode: i.reasonCode, message: i.message, retryable: i.retryable,
    }));
  }

  private emit(): void {
    clearTimeout(this.emitTimer);
    this.emitTimer = undefined;
    if (this.listeners.size === 0) return;
    const snap = this.list();
    for (const fn of this.listeners) fn(snap);
  }
}
