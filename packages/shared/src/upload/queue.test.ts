import assert from "node:assert/strict";
import { test } from "node:test";

import { ApiError } from "../http.ts";
import type { FileBody, InitMeta, UploadApi, UploadInstructions } from "./api.ts";
import { DELAYED_MESSAGE, processingLabel, reasonMessage } from "./errors.ts";
import { sha256Hex } from "./hash.ts";
import { UploadQueue, type UploadItem } from "./queue.ts";
import { MemoryResumeStore } from "./store.ts";
import { TransportError, type SendOptions, type Transport } from "./transport.ts";
import { validateFile } from "./validate.ts";

// ------------------------------------------------------------------ fakes
type F = {
  id: string; meta: InitMeta; version: number; status: string; current: number | null; reason: string | null;
  multipart: boolean; parts: Map<number, number>; posted: boolean; uploader: string; idem: string;
  delayed?: boolean;
};

class FakeServer implements UploadApi {
  partSize = 400;
  threshold = 1000;
  files = new Map<string, F>();
  calls: string[] = [];
  batchCalls: string[][] = [];
  /** login expired: every API call answers 401 (like the web app's server actions) */
  expired = false;
  /** expire the login when this method is next called */
  expireOn?: "init" | "status" | "batchStatus" | "complete";
  /** files named "stuck…" don't progress while this is set */
  holdStuck = true;
  /** complete() waits for this before answering */
  holdComplete?: Promise<void>;
  private n = 0;

  private gate(method: NonNullable<FakeServer["expireOn"]> | "newVersion" | "cancel") {
    if (this.expireOn === method) {
      this.expired = true;
      this.expireOn = undefined;
    }
    if (this.expired) throw new ApiError(401, "session_expired", "Your session expired.");
  }

  private body(f: F, withUpload = true): FileBody {
    const b: FileBody = {
      file_id: f.id, filename: f.meta.filename, mime: f.meta.mime, size: f.meta.size, version: f.version,
      current_version: f.current, status: f.status, reason: f.reason, reason_code: f.reason,
      delayed: f.delayed ?? false,
    };
    if (withUpload && f.status === "pending") {
      const missing = this.missingParts(f);
      b.upload = this.instructions(f, missing);
      if (f.multipart) b.uploaded_parts = [...f.parts.keys()].sort((a, c) => a - c);
    }
    return b;
  }

  private numParts(f: F) {
    return Math.max(1, Math.ceil(f.meta.size / this.partSize));
  }

  private missingParts(f: F) {
    return Array.from({ length: this.numParts(f) }, (_, i) => i + 1).filter((n) => !f.parts.has(n));
  }

  sign = 0;
  private instructions(f: F, parts: number[]): UploadInstructions {
    this.sign += 1;
    if (f.multipart) {
      return { type: "multipart", part_size: this.partSize, num_parts: this.numParts(f), expires_at: 0,
        parts: parts.map((n) => ({ n, url: `mem://${f.id}/part/${n}?sig=${this.sign}` })) };
    }
    return { type: "single", method: "POST", url: `mem://${f.id}/post?sig=${this.sign}`, fields: { key: f.id },
      expires_at: 0 };
  }

  async init(meta: InitMeta, key: string): Promise<FileBody> {
    this.gate("init");
    this.calls.push("init");
    for (const f of this.files.values()) {
      if (f.idem === key) return this.body(f);
      // like the API: the same file re-added while its upload never finished resumes it
      if (f.meta.sha256 === meta.sha256 && f.status === "pending" && f.version === 1
          && f.meta.filename === meta.filename) return this.body(f);
      if (f.meta.sha256 === meta.sha256 && !["pending", "rejected", "deleted"].includes(f.status)) {
        return { ...this.body(f, false), deduplicated: true };
      }
    }
    const f: F = { id: `file${++this.n}`, meta, version: 1, status: "pending", current: null, reason: null,
      multipart: meta.size > this.threshold, parts: new Map(), posted: false, uploader: "me", idem: key };
    this.files.set(f.id, f);
    return this.body(f);
  }

  async newVersion(fileId: string, meta: InitMeta, key: string, ifMatch?: number): Promise<FileBody> {
    this.gate("newVersion");
    this.calls.push(`newVersion:${ifMatch ?? "-"}`);
    const f = this.files.get(fileId)!;
    if (ifMatch !== undefined && ifMatch !== f.version) {
      throw new ApiError(409, "version_conflict", `file changed: latest version is ${f.version}`);
    }
    Object.assign(f, { meta, version: f.version + 1, status: "pending", reason: null,
      multipart: meta.size > this.threshold, parts: new Map(), posted: false, idem: key });
    return this.body(f);
  }

  async status(fileId: string): Promise<FileBody> {
    this.gate("status");
    this.calls.push("status");
    const f = this.files.get(fileId);
    if (!f) throw new ApiError(404, "not_found", "file not found");
    return this.body(f);
  }

  async batchStatus(ids: string[]) {
    this.gate("batchStatus");
    this.batchCalls.push([...ids]);
    const files: FileBody[] = [];
    const missing: string[] = [];
    for (const id of ids) {
      const f = this.files.get(id);
      if (!f) {
        missing.push(id);
        continue;
      }
      this.advance(f);
      files.push(this.body(f, false));
    }
    return { files, missing };
  }

  private advance(f: F) {
    const next: Record<string, string> = { uploaded: "scanned", scanned: "extracted", extracted: "indexed" };
    if (this.holdStuck && f.meta.filename.includes("stuck")) return; // e.g. a slow OCR job
    if (f.status === "verifying") f.status = "uploaded";
    else if (f.status === "uploaded" && f.meta.filename.includes("virus")) {
      f.status = "rejected";
      f.reason = "malware";
    } else if (next[f.status]) {
      f.status = next[f.status];
      if (f.status === "indexed") f.current = f.version;
    }
  }

  async complete(fileId: string): Promise<FileBody> {
    this.gate("complete");
    this.calls.push("complete");
    await this.holdComplete;
    const f = this.files.get(fileId)!;
    if (f.status !== "pending") return this.body(f, false);
    if (f.multipart) {
      const expected = this.numParts(f);
      for (let n = 1; n <= expected; n++) {
        const want = Math.min(f.meta.size, n * this.partSize) - (n - 1) * this.partSize;
        if (f.parts.get(n) !== want) {
          f.status = "rejected";
          f.reason = "part_sizes";
          return this.body(f, false);
        }
      }
    } else if (!f.posted) {
      throw new ApiError(400, "not_uploaded", "object not found in storage yet");
    }
    f.status = "verifying";
    return { ...this.body(f, false), status: "pending", verification: "queued" };
  }

  async cancel(fileId: string) {
    this.gate("cancel");
    this.calls.push("cancel");
    const f = this.files.get(fileId)!;
    // "verifying" is this fake's pending-after-complete
    if (f.status !== "pending" && f.status !== "verifying") {
      throw new ApiError(409, "not_pending", "only uploads that haven't completed can be canceled");
    }
    f.status = "deleted";
    f.reason = "canceled";
    return { status: "canceled" };
  }

  receive(url: string, size: number) {
    const m = /^mem:\/\/(\w+)\/(post|part\/(\d+))/.exec(url)!;
    const f = this.files.get(m[1])!;
    if (m[2] === "post") f.posted = true;
    else f.parts.set(Number(m[3]), size);
  }
}

class FakeTransport implements Transport {
  failures = new Map<string, number[]>(); // path (no query) -> statuses to throw, in order
  hang = new Set<string>();
  sent: string[] = [];
  active = 0;
  maxActive = 0;
  constructor(private server: FakeServer) {}

  private async go(url: string, body: Blob, opts: SendOptions = {}) {
    const path = url.split("?")[0];
    this.active += 1;
    this.maxActive = Math.max(this.maxActive, this.active);
    try {
      await new Promise((r) => setTimeout(r, 1));
      if (this.hang.has(path)) {
        await new Promise((_, reject) => opts.signal?.addEventListener("abort",
          () => reject(new TransportError(0, "aborted", true))));
      }
      const queue = this.failures.get(path);
      if (queue && queue.length) {
        const status = queue.shift()!;
        throw new TransportError(status, `fake ${status}`);
      }
      opts.onProgress?.(body.size);
      this.sent.push(path);
      this.server.receive(url, body.size);
    } finally {
      this.active -= 1;
    }
  }

  postForm(url: string, _fields: Record<string, string>, body: Blob, opts?: SendOptions) {
    return this.go(url, body, opts);
  }

  put(url: string, body: Blob, _h?: Record<string, string>, opts?: SendOptions) {
    return this.go(url, body, opts);
  }
}

function setup(over: Partial<ConstructorParameters<typeof UploadQueue>[0]> = {}) {
  const server = new FakeServer();
  const transport = new FakeTransport(server);
  const store = new MemoryResumeStore();
  const queue = new UploadQueue({
    api: server, transport, store, maxBytes: 10_000, backoffMs: 1, pollIntervalMs: 2, maxPollIntervalMs: 5,
    sleep: (ms) => new Promise((r) => setTimeout(r, ms)), ...over,
  });
  return { server, transport, store, queue };
}

const file = (name: string, size: number, fill = "x") =>
  new File([fill.repeat(size)], name, { lastModified: 1700000000000 });

const only = (q: UploadQueue): UploadItem => q.list()[0];

/** Resolves once `done(items)` holds (idle() waits for terminal states; "paused" isn't one). */
function until(q: UploadQueue, done: (items: UploadItem[]) => boolean, timeoutMs = 5_000): Promise<void> {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      unsub();
      reject(new Error(`timed out; states: ${q.list().map((i) => i.state).join(",")}`));
    }, timeoutMs);
    const unsub = q.subscribe((items) => {
      if (!done(items)) return;
      clearTimeout(timer);
      queueMicrotask(() => unsub());
      resolve();
    });
  });
}

// ------------------------------------------------------------------ tests
test("small file: POST upload → processing → ready", async () => {
  const { server, transport, queue } = setup();
  const states: string[] = [];
  queue.subscribe((items) => {
    const s = items[0]?.state;
    if (s && states.at(-1) !== s) states.push(s);
  });
  queue.add([file("notes.txt", 50)]);
  await queue.idle();
  const item = only(queue);
  assert.equal(item.state, "ready");
  assert.equal(item.uploadedBytes, 50);
  assert.deepEqual(states, ["queued", "hashing", "starting", "uploading", "completing", "processing", "ready"]);
  assert.deepEqual(transport.sent, [`mem://${item.fileId}/post`]);
  assert.deepEqual(server.calls, ["init", "complete"]);
});

test("multipart: parallel parts, retried 5xx, re-signed after 403", async () => {
  const { server, transport, queue } = setup();
  transport.failures.set("mem://file1/part/2", [500, 503]);
  transport.failures.set("mem://file1/part/3", [403]);
  queue.add([file("big.txt", 1500)]); // parts 400,400,400,300
  await queue.idle();
  assert.equal(only(queue).state, "ready");
  assert.equal(only(queue).uploadedBytes, 1500);
  assert.deepEqual([...server.files.get("file1")!.parts.entries()].sort(), [[1, 400], [2, 400], [3, 400], [4, 300]]);
  assert.ok(server.calls.includes("status"), "expired URL was re-signed via status");
  assert.ok(transport.maxActive > 1, "parts uploaded in parallel");
});

test("gives up after max retries with a retryable failure", async () => {
  const { transport, queue } = setup({ maxRetries: 2 });
  transport.failures.set("mem://file1/post", [500, 500, 500]);
  queue.add([file("a.txt", 10)]);
  await queue.idle();
  assert.equal(only(queue).state, "failed");
  assert.equal(only(queue).retryable, true);
});

test("resume after interruption sends only the missing parts", async () => {
  const shared = setup({ maxRetries: 0 });
  shared.transport.failures.set("mem://file1/part/3", [0]);
  shared.transport.failures.set("mem://file1/part/4", [0]);
  shared.queue.add([file("big.txt", 1500)]);
  await shared.queue.idle();
  assert.equal(only(shared.queue).state, "failed");

  // "reload": a new queue with the same resume store, same server, same file
  const queue2 = new UploadQueue({
    api: shared.server, transport: shared.transport, store: shared.store, maxBytes: 10_000,
    backoffMs: 1, pollIntervalMs: 2, maxPollIntervalMs: 5,
  });
  shared.transport.sent = [];
  queue2.add([file("big.txt", 1500)]);
  await queue2.idle();
  assert.equal(only(queue2).state, "ready");
  assert.deepEqual(shared.transport.sent.sort(), ["mem://file1/part/3", "mem://file1/part/4"]);
  assert.equal(shared.server.calls.filter((c) => c === "init").length, 1, "no second file created");
});

test("duplicate content short-circuits", async () => {
  const { queue } = setup();
  queue.add([file("a.txt", 20)]);
  await queue.idle();
  queue.add([file("copy.txt", 20)]);
  await queue.idle();
  assert.equal(queue.list()[1].state, "duplicate");
  assert.equal(queue.list()[1].message, "Already uploaded");
});

test("rejection reasons become friendly messages", async () => {
  const { queue } = setup();
  queue.add([file("virus.txt", 30, "v")]);
  await queue.idle();
  assert.equal(only(queue).state, "rejected");
  assert.equal(only(queue).reasonCode, "malware");
  assert.match(only(queue).message!, /malware/);
});

test("wrong part sizes are rejected at complete", async () => {
  const { server, transport, queue } = setup();
  const orig = server.receive.bind(server);
  server.receive = (url, size) => orig(url, url.includes("part/2") ? size + 1 : size);
  void transport;
  queue.add([file("big.txt", 1500)]);
  await queue.idle();
  assert.equal(only(queue).state, "rejected");
  assert.equal(only(queue).reasonCode, "part_sizes");
});

test("version conflict, then 'upload anyway'", async () => {
  const { server, queue } = setup();
  queue.add([file("doc.txt", 40)]);
  await queue.idle();
  const fileId = only(queue).fileId!;
  await server.newVersion(fileId, { filename: "doc.txt", size: 5, mime: "text/plain", sha256: "b".repeat(64) }, "other");

  queue.add([file("doc.txt", 41, "y")], { kind: "version", fileId, ifMatch: 1 });
  await queue.idle();
  const item = queue.list()[1];
  assert.equal(item.state, "conflict");
  assert.match(item.message!, /latest version is 2/);
  assert.equal(item.fileId, fileId, "the conflict links to the file");

  assert.equal(queue.retry(item.id), false, "conflicts need an explicit force");
  assert.equal(queue.retry(item.id, { force: true }), true);
  await queue.idle();
  assert.equal(queue.list()[1].state, "ready");
  assert.equal(queue.list()[1].version, 3);
});

test("cancel during transfer aborts and tells the server", async () => {
  const { server, transport, queue } = setup();
  transport.hang.add("mem://file1/post");
  const [item] = queue.add([file("slow.txt", 30)]);
  while (only(queue).state !== "uploading") await new Promise((r) => setTimeout(r, 1));
  assert.equal(await queue.cancel(item.id), true);
  await queue.idle();
  assert.equal(only(queue).state, "canceled");
  assert.ok(server.calls.includes("cancel"));
  assert.equal(await queue.cancel(item.id), false, "already terminal");
});

test("cancel that loses the race with complete keeps tracking the file", async () => {
  const { server, queue } = setup();
  let release!: () => void;
  server.holdComplete = new Promise<void>((r) => (release = r));
  const [item] = queue.add([file("race.txt", 30)]);
  while (only(queue).state !== "completing") await new Promise((r) => setTimeout(r, 1));
  server.files.get(only(queue).fileId!)!.status = "uploaded"; // the server already finished verifying it
  assert.equal(await queue.cancel(item.id), false);
  release();
  await queue.idle();
  assert.equal(only(queue).state, "ready");
});

test("progress events are coalesced; unchanged items keep their snapshot", async () => {
  const { transport, queue } = setup({ progressEmitMs: 50 });
  transport.hang.add("mem://file2/post");
  const [, big] = queue.add([file("a.txt", 10), file("b.txt", 30)]);
  let emits = 0;
  queue.subscribe(() => (emits += 1));
  while (queue.list()[0].state !== "ready") await new Promise((r) => setTimeout(r, 1));
  const before = queue.list()[0];
  emits = 0;
  // many progress events from the hung transfer → at most one emit inside the window
  const internal = (queue as unknown as { items: Map<string, { uploadedBytes: number }> }).items.get(big.id)!;
  const set = (queue as unknown as { set: (i: unknown, c: object) => void }).set.bind(queue);
  for (let n = 1; n <= 100; n++) set(internal, { uploadedBytes: n });
  assert.equal(emits, 0, "progress waits for the timer");
  await new Promise((r) => setTimeout(r, 80));
  assert.equal(emits, 1);
  assert.equal(queue.list()[1].uploadedBytes, 100);
  assert.equal(queue.list()[0], before, "the finished item's snapshot is reused");
  await queue.cancel(big.id);
});

test("client-side validation fails fast without calling the API", async () => {
  const { server, queue } = setup({ maxBytes: 100 });
  queue.add([file("evil.exe", 10), file("huge.txt", 101), file("empty.txt", 0)]);
  await queue.idle();
  assert.deepEqual(queue.list().map((i) => i.state), ["failed", "failed", "failed"]);
  assert.match(queue.list()[0].message!, /isn't supported/);
  assert.deepEqual(server.calls, []);
});

test("file concurrency limit and batched polling", async () => {
  const { server, transport, queue } = setup({ fileConcurrency: 2 });
  transport.maxActive = 0;
  queue.add(Array.from({ length: 5 }, (_, i) => file(`f${i}.txt`, 10 + i, String(i))));
  await queue.idle();
  assert.ok(queue.list().every((i) => i.state === "ready"));
  assert.ok(transport.maxActive <= 2, `at most 2 concurrent transfers, saw ${transport.maxActive}`);
  assert.ok(server.batchCalls.some((ids) => ids.length > 1), "several files polled in one request");
});

test("quota check uses the remaining-quota callback", async () => {
  const { queue } = setup({ remainingQuotaBytes: () => 5 });
  queue.add([file("a.txt", 10)]);
  await queue.idle();
  assert.match(only(queue).message!, /storage/);
});

test("sha256Hex matches a known digest", async () => {
  assert.equal(await sha256Hex(new Blob(["abc"])),
    "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
});

test("a file that takes longer than usual says so, and still finishes", async () => {
  // an outage or a long queue (the server's `delayed`): same status, a different message
  const { server, queue } = setup();
  queue.add([file("stuck-a.txt", 10)]);
  try {
    // first let the queue catch up with the held status, so only the delay can change the message
    await until(queue, (items) => items[0]?.state === "processing" && items[0].fileId !== undefined
      && items[0].serverStatus === server.files.get(items[0].fileId)?.status);
    server.files.get(only(queue).fileId!)!.delayed = true;
    await until(queue, (items) => items[0]?.message === DELAYED_MESSAGE);
  } finally {
    server.holdStuck = false; // whatever happened, let the file finish: a held file keeps the queue polling forever
  }
  await queue.idle();
  assert.equal(only(queue).state, "ready");
});

test("the delay message replaces the step, never a final state", () => {
  assert.equal(processingLabel("scanned", true), DELAYED_MESSAGE);
  assert.equal(processingLabel("scanned", false), "Reading text…");
  assert.equal(processingLabel("scanned"), "Reading text…");
  assert.equal(processingLabel("indexed", true), "Ready");
});

test("helpers", () => {
  assert.match(reasonMessage("no_text"), /text/);
  assert.equal(reasonMessage("weird", "server said so"), "server said so");
  assert.deepEqual(validateFile({ name: "A.PDF", size: 1 }, { maxBytes: 10 }), { ok: true, mime: "application/pdf" });
});

// ------------------------------------------------------------------ login expiry
test("login expiry pauses uploads instead of failing them, and sign-in resumes them", async () => {
  const { server, queue } = setup();
  server.expired = true;
  queue.add([file("a.txt", 30, "a"), file("b.txt", 40, "b")]);
  await until(queue, (items) => items.every((i) => i.state === "paused"));
  assert.equal(queue.needsSignIn, true);
  assert.equal(only(queue).message, "Paused: sign in again to continue");

  server.expired = false; // signed in again (in a popup; this page never navigated)
  queue.resumeAfterSignIn();
  await queue.idle();
  assert.ok(queue.list().every((i) => i.state === "ready"));
  assert.equal(queue.needsSignIn, false);
});

test("files queued while the login is expired wait instead of failing one by one", async () => {
  const { server, queue } = setup({ fileConcurrency: 1 });
  server.expireOn = "init";
  queue.add([file("1.txt", 10, "1"), file("2.txt", 11, "2"), file("3.txt", 12, "3")]);
  await until(queue, (items) => items[0].state === "paused");
  await new Promise((r) => setTimeout(r, 20));
  assert.deepEqual(queue.list().map((i) => i.state), ["paused", "queued", "queued"]);
  assert.equal(server.calls.filter((c) => c === "init").length, 0);

  server.expired = false;
  queue.resumeAfterSignIn();
  await queue.idle();
  assert.ok(queue.list().every((i) => i.state === "ready"));
});

test("expiry after a big transfer resumes without re-sending any part", async () => {
  const { server, transport, queue } = setup();
  server.expireOn = "complete"; // all 4 parts reached storage, then the login ran out
  queue.add([file("big.txt", 1500)]);
  await until(queue, (items) => items[0].state === "paused");
  assert.equal(transport.sent.length, 4);

  server.expired = false;
  queue.resumeAfterSignIn();
  await queue.idle();
  assert.equal(only(queue).state, "ready");
  assert.equal(transport.sent.length, 4, "no part uploaded twice");
  assert.equal(server.calls.filter((c) => c === "init").length, 1, "same file, not a second one");
});

test("expiry while polling stops polling and resumes it after sign-in", async () => {
  const { server, queue } = setup();
  server.expireOn = "batchStatus";
  queue.add([file("doc.txt", 25)]);
  await until(queue, () => queue.needsSignIn);
  assert.equal(only(queue).state, "processing"); // the server is still working on it
  const polls = server.batchCalls.length;
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(server.batchCalls.length, polls, "no polling while signed out");

  server.expired = false;
  queue.resumeAfterSignIn();
  await queue.idle();
  assert.equal(only(queue).state, "ready");
});

test("a re-added file whose upload never finished resumes instead of being a duplicate", async () => {
  const { server, transport, queue } = setup({ maxRetries: 0 });
  transport.failures.set("mem://file1/post", [0]); // connection dropped
  queue.add([file("notes.txt", 50)]);
  await queue.idle();
  assert.equal(only(queue).state, "failed");

  // no resume entry for small POST uploads: a fresh queue (new tab) adds it again
  const queue2 = new UploadQueue({ api: server, transport, store: new MemoryResumeStore(), maxBytes: 10_000,
    backoffMs: 1, pollIntervalMs: 2, maxPollIntervalMs: 5 });
  queue2.add([file("notes.txt", 50)]);
  await queue2.idle();
  assert.equal(only(queue2).state, "ready");
  assert.equal(only(queue2).fileId, "file1");
});

// ------------------------------------------------------------------ polling beyond 100 files
test("every processing file is polled, not just the first 100", async () => {
  const { server, queue } = setup({ fileConcurrency: 20 });
  // 100 slow files first, then 5 quick ones: the quick ones must not wait behind them
  queue.add(Array.from({ length: 100 }, (_, i) => file(`stuck-${i}.txt`, 5 + (i % 50), `s${i}`)));
  queue.add(Array.from({ length: 5 }, (_, i) => file(`quick-${i}.txt`, 7, `q${i}`)));
  try {
    await until(queue, (items) => items.filter((i) => i.name.startsWith("quick")).every((i) => i.state === "ready"));
    assert.ok(server.batchCalls.every((ids) => ids.length <= 100), "never more than 100 ids per request");
    assert.ok(server.batchCalls.some((ids) => ids.length === 100), "full batches used");
  } finally {
    server.holdStuck = false; // let everything finish so polling stops (pass or fail)
    await queue.idle();
  }
});
