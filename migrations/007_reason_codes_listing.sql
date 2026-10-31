-- machine-readable rejection/failure reasons (UIs translate these)
ALTER TABLE file_versions ADD COLUMN IF NOT EXISTS reason_code text;

-- "My files" / "Shared with me" listings (latest version per file)
CREATE INDEX IF NOT EXISTS files_owner_live ON files (owner_id) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS file_versions_updated ON file_versions (updated_at DESC, file_id DESC);
CREATE INDEX IF NOT EXISTS file_versions_name ON file_versions (lower(filename), file_id);
