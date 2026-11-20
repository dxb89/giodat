# 3. Pipeline

- Date: 2026-11-01
- Status: Accepted; extraction's isolation replaced by 17 and 28

- **Chained Kafka topics + transactional outbox + idempotent stages** (choreography). Considered
  Temporal/Step Functions: better for branching/fan-out (per-page OCR), not worth another
  stateful system for a linear flow yet. Hybrid (Kafka ingress → workflow per file) is the upgrade path.
- Status per version; conditional transitions; reconciler re-kicks stuck stages up to
  `MAX_STAGE_ATTEMPTS` then marks FAILED (so DLQ'd files never hang).
- Extraction in a resource-limited subprocess (prod: no-network gVisor/Firecracker container).
