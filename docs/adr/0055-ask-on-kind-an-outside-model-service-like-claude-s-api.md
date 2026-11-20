# 55. Ask on kind: an outside model service, like Claude's API

- Date: 2026-11-12
- Status: Accepted

Kind could only answer extractively (no way to give it a key). The user wanted the local model as an *external*
service, the way production calls Claude's API, and one setup for both:
- **One switch:** `var.llm_backend` (extractive | anthropic | ollama); the key lives in OpenBao (`llm`) and reaches the
  two APIs only. Claude's key is the user's own: never generated, never in the repo.
- **The local model outside the cluster** (`deploy/llm`, like the backups store): Ollama on a Docker network with no
  way out; nginx in front with its own CA, a bearer key and one call (POST /api/chat: no pull, no delete). The app
  gained `OLLAMA_API_KEY` (a secret) and `OLLAMA_CA_CERT`: TLS is verified against it, never skipped.
- **The model isn't copied:** compose's volume is mounted read-only; Ollama rewrites its manifests as it starts
  (manifests-v2), so those (bytes) are copied into a tmpfs and the blobs (gigabytes) linked.
- **Differences from Claude's API, kept:** a bearer header (Anthropic's is `x-api-key`), and a lab CA (a public one
  there). nginx compares the key as a plain string (no constant-time check): the lab only.
