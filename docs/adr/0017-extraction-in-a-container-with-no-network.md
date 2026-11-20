# 17. Extraction in a container with no network

- Date: 2026-11-03
- Status: Accepted; the Kubernetes sidecar plan replaced by 28

- The rlimit'd child kept a parser exploit away from the worker's credentials, not from the
  network (Postgres, Kafka, ES, Redis). Now `worker-extract` keeps the storage key and the
  Kafka consumer, and the `extractor` container (same image, `network_mode: none`, read-only,
  no capabilities, no environment) does the parsing, still in an rlimit'd child per request.
- Transport: a Unix socket on a shared volume (works with no network; a sidecar in a pod).
  Up to `--concurrency` sandboxes at once (default 1, a sidecar per worker). Workers sharing one
  beyond that get "busy" after one extraction's time limit (`ExtractorBusy`, retried via the
  retry tiers) instead of queueing unseen until their socket timeout and retrying in a loop.
- Failure split: a verdict about the file comes back as `{"error"}` → `PermanentError` (file
  marked failed); an unreachable or crashed extractor is an OSError/ValueError → retried.
- Found on the way: on a timeout, `subprocess.run` killed the Python child but then waited for
  its output pipes, which a still-running `pdftoppm`/`tesseract` held open. The child now runs
  in its own process group, killed as a whole.
