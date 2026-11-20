# 2. Upload path

- Date: 2026-11-01
- Status: Accepted

- **Direct-to-storage via presigned URLs**; API never proxies bytes.
- **Presigned POST with exact `content-length-range`** for single uploads (PUT can't limit size);
  multipart part sizes validated at `complete`, upload aborted on mismatch.
- **Completion is a trust boundary**: `complete` only HEADs and enqueues a finalize request; the
  finalizer worker verifies size + SHA-256 (storage-side checksum fast path when available).
  Hashing never runs on API threads.
- Storage events are hints (at-least-once, unordered); **reconciler** backstops lost events.
- **Untrusted bucket → scan → write the scanned bytes (re-checked against the declared SHA-256) to the clean bucket**; nothing downstream reads untrusted. Not a server-side copy: the upload URL stays valid for `PRESIGN_TTL_S`, so the object could be replaced between the scan and a copy.
- Local dev: SeaweedFS has no S3 bucket notifications → `adapter/` turns filer events (Kafka,
  protobuf) into S3-shaped events so production finalizer code is unchanged.
