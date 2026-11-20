# 24. The outage flag's freshness follows STUCK_AFTER_S

- Date: 2026-11-05
- Status: Accepted; changes 23

- **Changed:** 23's fixed 5-minute freshness window becomes `2 x STUCK_AFTER_S` (30 min by default).
- **Why (code review):** during an outage only failing messages refresh the flag. A waiting file's
  message fails when the reconciler re-sends it, through its retry tiers, then dead-letters; the next
  re-send comes `STUCK_AFTER_S` after the last. With short tiers or a long `STUCK_AFTER_S` that quiet gap
  outlasted 5 minutes: the flag went stale mid-outage, counting resumed and files failed. Re-sends come once
  per `STUCK_AFTER_S` plus the reconciler's interval, so twice `STUCK_AFTER_S` outlasts the gap while the
  interval stays below `STUCK_AFTER_S` (compose: 15 s); no new setting.
- **Cost:** if every worker of a stage dies, counting resumes after 30 minutes instead of 5 (it only
  delays failing files that are truly stuck).
