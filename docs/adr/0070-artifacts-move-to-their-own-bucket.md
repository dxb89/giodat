# 70. Artifacts move to their own bucket, in three releases

- Date: 2026-11-24
- Status: Accepted; steps 1 and 2 done, step 3 to come; steps 2 and 3 amended by 71

A version's artifact (its extracted text, `artifacts/<key>/chunks.json`) lived in `uploads-clean`, the bucket users
download scanned files from. So the extract worker, the service that opens hostile files, held a key that could write
all of it: a worker compromise could replace a scanned file others download (STATUS, found with the 2026-11-11 audit;
parked behind the no-network sandbox, which only parses, and holds no key). Common practice: each service's
credentials reach only what its job needs; derived data apart from what users get.

- **`uploads-artifacts`**: artifacts go there. The extract worker will read the clean bucket and write only the
  artifacts bucket; the index worker reads only artifacts; the files-proxy still serves only the clean bucket, so an
  artifact is never downloadable.
- **In three releases**, because where an artifact lives is a contract between deployables (extract writes it; index,
  reindex and the API's restore read it) and a rollout runs both releases at once (CLAUDE.md, "Contracts change
  compatibly"):
  1. **expand** (this one): written to both buckets, read from the artifacts bucket first and the clean one after,
     deleted from both (every ending, the extract stage's cleanup, the orphan sweep covers the new bucket). The
     previous release keeps finding what this one writes, and this one what the previous one wrote.
  2. written to the artifacts bucket only; the `extract` identity loses `Write:uploads-clean` (the gain); a one-off
     tool moves the old artifacts over.
  3. **contract**: the clean bucket's reads and deletes go, and the `index` identity's `Read:uploads-clean`.
  Each step waits for the previous one to be released everywhere (STATUS).
- **One home for the rule:** `giodat/artifacts.py`; every writer, reader and deleter goes through it, so each step is
  one change there plus the identities.

- **Rolling back across step 1** (or a rollout's old pods): the older deleter removes an ended version's artifact
  only from the clean bucket, so its copy in `uploads-artifacts` stays until the orphan sweep (RUNBOOK "Orphaned
  storage objects") deletes it.
- **The artifacts bucket must exist before this release rolls out** (`init-buckets` makes it): the extract worker
  only writes it, and a bucket check needs read rights, so its outage detection can't see a missing one; its writes
  would fail and be retried, then dead-lettered.

Cost: until step 2, artifacts are stored twice (they are small: text, not the files), and the extract worker keeps
its write to the clean bucket.
