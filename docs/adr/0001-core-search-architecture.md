# 1. Core search architecture

- Date: 2026-11-01
- Status: Accepted; the hashing embedder replaced by 19

- **Document-sharded inverted index** (each shard holds full docs) over term sharding: simpler,
  even load, writes touch one shard; cost is scatter-gather on every query → mitigated by
  replicas, caching, hedged requests, partial results.
- **Capacity reference** (1B docs, 5k QPS): ~100 × 30 GB shards, ~75 × 16-core nodes; size is
  driven by CPU from fan-out, not storage. Tail latency: with 100 shards, query p50 ≈ shard p99.
- **Hybrid search**: BM25 + vectors fused with **reciprocal rank fusion in the app** (works on
  any ES license, testable in memory). Vectors: 384-dim, **int8_hnsw pinned in the mapping**
  (newer ES defaults ≥384 dims to bbq_hnsw). Default embedder is a hashing embedder (no
  model download; lexical-ish); `EMBEDDER=sentence-transformers` for real semantics (since replaced by the `embeddings` service, see 19).
- **Index chunks, not files** (~300 words, 50 overlap, page metadata); collapse to best chunk per file.
