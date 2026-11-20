# 49. The deleter acts on what Postgres says, not on what a message says

- Date: 2026-11-12
- Status: Accepted

Found by the security audit of 2026-11-11 (finding 1). Every stage worker may write the retry topics (it parks its own
retries there), and the retrier republishes a retry into the topic its envelope names. So a compromised worker
(the extract worker handles text from hostile files) could send anything into `files.deleted`, and the deleter
deleted the bytes and index chunks of whatever file and storage key the message named, and purged whatever user it
named: other tenants' data destroyed while Postgres still said `indexed`. Every other stage was already safe: it
loads its record and acts on its state (invariant 2). Now the deleter does too: a version's bytes go only when its
record is dead (for a whole-file deletion, the file deleted), with the keys and upload id from that record; a purge
only when the user carries `purge_requested_at` (migration 015, set with the job in one transaction) and the message
names the user's own tenant. A refusal is counted (`giodat_deleter_refused_total`) and logged. Not done: per-stage
retry topics with their own ACLs (a worker could still re-inject a genuine-but-old message into another stage, which
the stages' own checks make harmless).
