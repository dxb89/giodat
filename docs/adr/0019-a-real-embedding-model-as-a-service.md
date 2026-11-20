# 19. A real embedding model, as a service

- Date: 2026-11-03
- Status: Accepted

- `EMBEDDER=hashing` hashed words: the "vector" half of hybrid search was a second keyword
  search. Options were in-process (torch in every API/index image, model memory per process,
  query embedding on API threads), a hosted embedding API (every document's text to a third
  party, per-token cost on every reindex), or our own service. Chosen: our own service, Hugging
  Face text-embeddings-inference on CPU, `intfloat/multilingual-e5-small` (multilingual: tenants'
  documents aren't all English; 384 dims, so the mapping didn't change; 512 tokens, room for a
  300-word chunk in most languages; MIT). Pinned image tag and model revision.
- e5 is asymmetric (`query: ` / `passage: `): the `Embedder` port got `kind`.
- Measured on the dev machine (6 cores): 32 chunks per request took 5.5 s, and a query arriving
  meanwhile waited ~5.3 s (the server runs one batch at a time); 8 chunks take ~1.1 s, queries
  wait ~1 s. So document batches of 8, and two limits: 60 s per batch, 2 s per query (then
  keyword-only). One 10 s limit for both would have stalled searches and retried whole files.
- A time budget per file (`EMBED_BUDGET_S`), like OCR's: nothing capped the chunks per file,
  and at ~7 chunks/s a 25 MB text file (~16k chunks) needs ~40 min: past STUCK_AFTER_S and
  Kafka's poll interval, it would be handed out again and start over, forever. Past the budget
  the rest is indexed without a vector (keyword search still finds it; ES kNN skips documents
  without one: checked against the stack). Reindex has no budget (offline: it embeds everything).
- The in-process `SentenceTransformerEmbedder` (and its `embeddings` extra: torch, CUDA wheels,
  transformers; 809 lines of `uv.lock`) was removed: never run, and a second copy of the prefix logic.
- The model is recorded in the index's `_meta`; `EmbeddingCheck` compares it with the configured
  one (re-read every minute, so a `reindex --swap` needs no restart). Mismatch: keyword-only
  search, `/readyz` embedder not ok, the index worker stops (startup, and per message via
  `EmbeddingMismatch`, a SystemExit: StageRunner neither retries nor commits it). Readiness also
  compares the service's own `model_id` (`/info`) with `EMBEDDING_MODEL`. An outage of the service: the
  keyword half answers alone. Both are counted (`searchsvc_search_vector_skipped_total`).
