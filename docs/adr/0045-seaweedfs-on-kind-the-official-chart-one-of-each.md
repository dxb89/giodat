# 45. SeaweedFS on kind: the official chart, one of each

- Date: 2026-11-11
- Status: Accepted

The user's choice: the chart's layout (master, volume server, filer, S3 gateway as separate pods) as it's run, one
replica each (the replicated layout needs more nodes and memory than the lab has). The app is unchanged: `seaweedfs`
is a name for the gateway, like `postgres` and `kafka`. The chart's defaults were not taken as they come: its
ClusterRole lets the pods create and delete pods in every namespace (for a disk-resize job), on the service that
stores hostile uploads; off, with the job, and no API token in the pods. Contracts changed in two steps (expand, then
contract, CLAUDE.md): the identities Secret carried both keys and Kafka's filer listener admitted both pods until the
old pod was gone. Data moved at the S3 level (the stores' on-disk layouts differ): copied and verified by SHA-256 while
the old store served, then the switch; the copy's "object created" events for `uploads-untrusted` were harmless, the
finalizer being idempotent (invariant 2). WAL archived between the copy and the switch went only to the old store, so
a fresh base backup and the restore drill followed. The old store's volume was deleted after the checks (the user's
OK). The chart also sets no security context; the pods run as the image's own user with RuntimeDefault seccomp, no
privilege escalation and no capabilities (as the base's pods did).
