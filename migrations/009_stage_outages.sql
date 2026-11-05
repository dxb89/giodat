-- A pipeline stage whose dependency is down (an outage, not a lost message): set by the
-- stage's workers when a ping fails, refreshed while it stays down, cleared on success.
-- The reconciler doesn't count attempts for a stage with a fresh row.
CREATE TABLE IF NOT EXISTS stage_outages (
    stage       text PRIMARY KEY,
    down_since  double precision NOT NULL,
    seen_at     double precision NOT NULL
);
