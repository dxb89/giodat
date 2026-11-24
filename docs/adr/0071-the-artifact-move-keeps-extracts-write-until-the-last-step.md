# 71. The artifact move: extract keeps its write until the last step; the move has its own identity

- Date: 2026-11-25
- Status: Accepted

ADR 70 planned to take the extract worker's `Write:uploads-clean` away in step 2, together with the code change that
stops writing there. Doing step 2 showed two things that plan didn't settle.

- **A right goes only after no running code needs it.** A rollout across step 2 (and a rollback) still runs step-1
  pods, which write a clean copy of every artifact; without the right those writes are refused, retried and
  dead-lettered, and a file can fail. Common practice for contracts (CLAUDE.md, "Contracts change compatibly"): the
  code stops using something in one release, and the permission goes in the next. So step 2 changes the code only
  (written and copied to `uploads-artifacts`, the extract stage's own cleanup there only); step 3 takes the right,
  with the fallback reads. The security gain arrives with step 3, one release later than ADR 70 said.
- **The move of old artifacts runs with its own identity** (the user's choice): `artifacts-move`, with what moving
  needs and nothing else (list, read and delete in the clean bucket; read and write in the artifacts bucket),
  `admin move-artifacts` as compose's tools service and a suspended CronJob on Kubernetes, storage the only egress
  beyond what every app pod gets (DNS, the trace collector). Not the sweep's key widened (it would read every file
  until step 3), nor the Admin key in an ad-hoc Job. SeaweedFS has no delete-only right, so its `Write:uploads-clean`
  could also overwrite a file: another reason it goes with step 3.
- **The cost line of ADR 70** changes accordingly: artifacts are stored once from step 2 (until the move, older
  ones stay in the clean bucket and are read from there); the extract worker's write to the clean bucket lasts until
  step 3.

Found while doing it: ESO's template couldn't render an identity name with a hyphen (`artifacts-move`) and the cluster
kept its old Secret for hours without an alert (fixed; the alert is in STATUS).
