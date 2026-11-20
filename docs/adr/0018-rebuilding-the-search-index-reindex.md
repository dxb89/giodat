# 18. Rebuilding the search index (`reindex`)

- Date: 2026-11-03
- Status: Accepted

- The index is derived data, so it's rebuilt from the source of truth (Postgres: which version
  is current, its ACL; the artifacts: its chunks), not copied with ES `_reindex`: that needs the
  old index, and can't change the embedding model.
- Workers stopped during the rebuild, not dual writes or a catch-up pass: shares and deletes
  don't move `files.updated_at`, so a catch-up would miss them; with the workers stopped, nothing
  changes the index meanwhile, and their queued messages are idempotent and replayed after the
  swap. Cost: new uploads wait for the rebuild.
- The count check before the swap: fewer than written means lost writes; more means a re-run
  into an index with files deleted since. Either way the alias stays where it was.
- `chunk_documents` (pipeline.py) builds the documents for both the index stage and `reindex`,
  so a rebuilt index is identical to the one the pipeline wrote (a test compares them).
