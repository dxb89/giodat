# 6. Collaboration features

- Date: 2026-11-01
- Status: Accepted; facet counting changed by 12 (recounted against Postgres)

- **Versioning**: `files` (identity) + `file_versions` (per upload). Swap on INDEXED only,
  pointer only moves forward, `If-Match` for lost updates, restore copies bytes + chunks
  (skips scan/extract), retention via `keep_versions`.
- **Roles**: owner / editor (versions, restore, history) / viewer (read current). 404 vs 403 rule.
- **Sharing** within a tenant by email (recipient must have signed in once — SCIM would fix);
  ACL mirrored to ES via `files.acl` events that always apply the *current* ACL.
- **Audit log**: append-only table, tenant-admin read API, per-file activity, fail-closed for reads.
- **Filters & facets**: type/scope/owner/date; facets count files via cardinality aggs, each facet
  ignores its own selection.
- **Ask your documents**: retrieval through the same access-checked path; untrusted text fenced;
  citations validated; Claude via Messages API or extractive fallback; own rate-limit group.
