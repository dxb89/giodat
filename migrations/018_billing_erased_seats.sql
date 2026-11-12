-- A purged user's seats (DESIGN_LOG 53): their id in a period's seat set is replaced by a placeholder row that only
-- says when they were erased, so the set keeps its size and nothing identifies the person.
ALTER TABLE tenant_seats ADD COLUMN IF NOT EXISTS erased_on date;
