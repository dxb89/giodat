-- A purged user's seat (DESIGN_LOG 53): set when the purge finishes, a random id that stands for them in every seat
-- set from then on, with the day they were erased. The rollup counts them by it, so a day they acted on still has
-- their seat (once: the id is fixed), and their own id never comes back from the audit log. Expand only.
ALTER TABLE users ADD COLUMN IF NOT EXISTS erased_seat text;
ALTER TABLE users ADD COLUMN IF NOT EXISTS seats_erased_on date;
