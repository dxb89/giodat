# 20. The reconciler tells a backlog from a lost message

- Date: 2026-11-03
- Status: Accepted; outages no longer count, by 23

- "Stuck for STUCK_AFTER_S" meant "lost": re-publish, count, and after MAX_STAGE_ATTEMPTS mark
  failed. With embedding at ~7 chunks/s, a folder drop queues ~45 min of indexing; in compose
  (4 x 300 s) everything waiting past ~20 min was marked failed, and the original message then
  found it failed and did nothing: good files lost for good.
- Signal: has the stage moved any file on (a later pipeline status, `updated_at` within
  STUCK_AFTER_S)? Postgres has that (`repo.progressed_past`, an index probe). Kafka consumer lag
  would be more exact but needs the partition of each key; the reconciler stays Kafka-free.
- In a backlog the file is still re-published, just not counted: a message that really was lost
  is recovered even while traffic never stops; behind the original, the copy is a no-op.
- Fixed the same day (found in the repo audit): "not counted in a backlog" also covered files whose
  message fails every time (bytes gone, clamd's size limit, an index write ES rejects): re-sent
  and dead-lettered forever, "processing" forever, quota never released. Now each dead letter
  counts (`StageRunner.on_dead_letter` → `Reconciler.count_dead_letter`), backlog or not: waiting
  files never reach the DLQ, so they still never fail. clamd's size refusal became a rejection
  (`too_large`), and cancel changes the database before it deletes bytes (it raced verification).
- Second audit, same day: `delete_version` had cancel's race (fixed the same way: conditional
  change first, 409 when it lost). Housekeeping jobs run independently (a failing audit purge had
  stopped usage rollups), and purges delete in batches under the statement timeout.
- Third audit: a 2 MB file without whitespace is one chunk; ES refused to highlight it (400, checked
  on the stack), failing every search that found it: highlight `max_analyzed_offset`. Also: LLM
  4xx answer 503 (counted, logged) instead of a bare 500; the IP guard got its own thread limiter.
- Fourth audit: a dead version releases its quota but its bytes stayed until the file was deleted:
  uploads that fail on purpose were free, unlimited storage. Failing a version now queues the
  existing version-scope deletion (stage `_fail`, the reconciler's "stuck"); the quarantine keeps
  rejected bytes 30 days (bucket lifecycle). PDFs over the page limit (`max_pages`) are counted before extraction.
