-- A purge is recorded on the user (DESIGN_LOG 49): the deleter acts on a purge message only when its user carries
-- this mark, set in the same transaction that queues the job. A purge message alone (every stage worker may write
-- the retry topics, which the retrier republishes) must not deactivate anyone or delete their files.
-- Expand only: a nullable column, which the running release neither reads nor writes.
ALTER TABLE users ADD COLUMN IF NOT EXISTS purge_requested_at double precision;
