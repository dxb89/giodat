# 59. An upgrade drill on kind: back to the previous release, then forward, under traffic

- Date: 2026-11-18
- Status: Accepted; writes and short lock waits added by 69

Invariant 16 says migrations only expand, so the previous release keeps working on this one's schema while a rollout
runs; nothing proved it. `make kind-upgrade-drill`:
- **Under traffic** (`kind-traffic.py`, shared with the rollout check): the routed apps, plus a signed-in user of the
  drill's own tenant reading through the API (files, me, search: Postgres and Elasticsearch). Only 200 counts. Not
  `/readyz`: its 503 is a pod asking to leave the rotation, which the first run showed it does when the machine is busy
  (a 1 s readiness timeout during builds and `migrate`): the mechanism working, not a failed request.
- **Back, then forward:** the previous release's images (`PREVIOUS`, default Gitea's `main`: what was last released)
  are built from its own checkout, tagged `previous` in the lab registry (the cleanup keeps tagged images) and
  deployed the GitOps way (`kind-deploy.sh`, the same path as `kind-up`); the old code then runs against this
  release's schema, the exact state of a rollout after `migrate`. Then `make kind-up` rolls this tree in.
- **Today's manifests with the previous images:** the previous release may predate kind's overlay. That limits which
  releases qualify: the first run used Gitea's `main` of 2026-11-07, older than kind's hardening and Elasticsearch's
  TLS, and failed for that (its adapter ran as root; its API didn't know `ES_CA_CERT`: search 500), not for its
  schema. A release before 9fb9aeb (2026-11-12) can't be drilled; pass `PREVIOUS=` a commit that ran on kind.
- **What it found, with 9fb9aeb** (2026-11-12, before metering's schema): the old code on the new schema answered
  every read (invariant 16 held for reads), but the rollouts themselves dropped requests (502s from the edge) when
  every pod rolls at once on the CPU-capped lab, which the one-at-a-time rollout check never showed:
  1. the 5 s pre-stop pause was shorter than the edge took to drop a stopping pod: now 15 s (the usual production
     value; the grace period of 120 s still covers it plus the slowest ask);
  2. the APIs' liveness check gave up after the default 1 s and had no startup allowance: a new pod, slow on a busy
     node, was restarted while serving just as the old ones retired, and no API pod was left. Now 5 s per check, and
     a startup probe (60 s) before liveness begins: liveness restarts a hung process, not a slow one.
  After both: 0 failed requests in 17,637.
- **Not covered yet:** `migrate` applying a migration while the old code serves (the drill starts on the new schema,
  so the forward step has nothing to migrate: a migration that locks a table, or breaks old code only while it runs,
  would pass), and writes (uploads, shares, versions, the outbox messages old workers consume). Both need a database
  at the previous release's schema, and traffic that writes (STATUS g).
