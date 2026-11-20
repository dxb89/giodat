# 46. The audit log in monthly partitions

- Date: 2026-11-11
- Status: Accepted

From the design review (item 4), done for practice before load needs it, with the user. Every search, question,
download and upload writes an audit row, kept ~13 months: at real traffic the biggest table, and retention's
row-by-row DELETEs bloat it and its indexes. Now range partitions by calendar month (UTC) of `created_at`; retention
drops whole months. Partition DDL isn't the app role's (invariant 7b): the owner defines two SECURITY DEFINER functions
(fixed search_path, a 2 s lock_timeout so queued DDL never holds up the fail-closed audit inserts), the only ones
`giodat_app` may call; this grants nothing new, the role could already delete expired rows. A DEFAULT partition takes
a row whose month doesn't exist yet, so a missed housekeeping run can't fail an audit write; making the month moves
those rows in. Inserts and queries are unchanged, so the running release works on the new schema (invariant 16); the
memory store has no partitions and answers the same. The migration copies the rows in its transaction (fine at this
size; at production size: attach the old table as one partition and move it month by month). Not done: keeping
search/question events apart from security events (the review's option): same retention today, no reason yet. Fixed
by 014 after the review: the month arithmetic followed the session's time zone (a non-UTC server or session would
have made months with gaps or overlaps); the functions now run in UTC. Dropping a month locks the parent table, so
audit writes (and the fail-closed reads behind them) can wait up to the 2 s lock_timeout once a month; two runs at
once: the loser errors, housekeeping logs it and retries next run.
