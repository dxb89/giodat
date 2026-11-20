# 30. A local model for ask, isolated like the extractor

- Date: 2026-11-07
- Status: Accepted; a busy or failing model degrades instead of 503 since 31

With the user: `ask` can be answered by a local model through Ollama (`LLM_BACKEND=ollama`), opt-in through
`docker-compose.ollama.yml`, so ask works without a Claude key or for practice. The adapter implements the same LLM
port and sends the same system prompt and fenced sources, so the citation checks hold whichever model answers; every
failure (down, slow, the model not pulled) is `LLMUnavailable`, a 503 with Retry-After, never a 500.

- **Ollama runs in its own container**, on a network only `api` and `api-internal` join, `internal` (no route
  out): only the services that ask can reach it, and the model server can't reach the internet. Under rootless
  Docker containers can't reach the host's loopback anyway, and opening that up would expose every host service
  to every container (CI's job containers included).
- **The model is copied, never downloaded twice:** pulled once on the host (resumable on this network), then
  `make ollama-seed` copies just that model's manifest and blobs into the container's volume.
- **Sized to the machine:** a 3-4B model on this CPU answers one question at a time (`ASK_MAX_CONCURRENT=1`, the next
  asker gets 503 busy at once), from 3 passages (`ASK_MAX_CHUNKS=3`), within 90 s (`LLM_TIMEOUT_S`; measured 23-39 s
  per answer idle, 63 s while CI built). `mistral` 7B was too slow here (2 tokens/s); the user chose
  `ministral-3:3b` (Mistral's small model) over `qwen2.5:1.5b`.
