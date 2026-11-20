# 60. Kafka and Elasticsearch on three nodes each: tried, measured, reverted

- Date: 2026-11-18
- Status: Reverted: kept as the record of the trial

One ES node and one Kafka broker mean a node lost is an outage, and their PodDisruptionBudgets block every drain.
Three of each were built and run (the user's choices: one per kind node, the control plane taking the third; the
lab's sizes, 768 MB / 512 MB heaps; Kafka's topics at 3 replicas, min.insync.replicas 2). It worked: both clusters
healthy, every partition's three replicas in sync, the ES index with a replica on another node, the rollout check
clean. But this machine has 6 CPUs: during the stack tests kind took up to 4.3 and the local model 1.4-2.2, so asks
and indexing ran past the tests' limits (the ask and both version tests failed, twice; they pass with one node of
each). The user chose to go back to one node each and record k as needing a bigger machine. Learned on the way, kept:
- **Kafka can't be grown or shrunk in place here:** its controller quorum is static and Strimzi 1.3.1 has no way to
  change the voters safely (new empty controllers can outvote the old one and wipe the metadata). Re-forming works
  (RUNBOOK): at an idle moment, the pool and its volumes deleted with the operator paused, a new pool applied; the
  Kafka resource keeps the cluster id and certificates, the operators recreate topics, users and ACLs, and consumers
  start from `earliest`. Done twice (1 to 3, 3 to 1) with nothing lost.
- **ES's disk watermarks are in free space on kind** (10 / 6 / 3 GB): its nodes see the host's whole shared disk, and
  at 91% of 295 GB the default percentages refused a replica with 26 GB free (at 95% they'd make the index read-only).
  `es/chunks-index.json` sets `auto_expand_replicas: 0-1` (a replica wherever there's a second node).
- **Docker 29 dropped `builder prune --keep-storage`:** kind-up's cleanup had done nothing and the build cache grew to
  30 GB (the disk at 94%); now cache unused for two days goes, and the lab's dangling images.
- **Order matters when moving pods off a node:** lowering the control plane's cap before ES and Kafka had left it
  starved the API server; CNPG lost it, failed its primary's liveness and failed over (to giodat-pg-2, cleanly).
  Lower a node's cap only after what it holds has moved.
