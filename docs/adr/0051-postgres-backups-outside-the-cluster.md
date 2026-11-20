# 51. Postgres backups outside the cluster

- Date: 2026-11-12
- Status: Accepted

The user's request, to imitate a real deployment: the kind lab's base backups and WAL went to the cluster's own
SeaweedFS, so losing the cluster lost its backups too. They now go to `deploy/pgbackups`, a store in the same shape
as Terraform's state bucket (43): its own SeaweedFS container outside the cluster, its own volume, HTTPS with its own CA
(with proper CA extensions: Python 3.13+, barman's, refuses a CA without keyUsage), an admin key only its setup
uses and a CNPG key for the one bucket. CNPG's key is born in OpenBao (`giodat/pgbackups`), so ESO hands it to the
cluster like every other credential; the CA reaches the chart's `endpointCA` as a Secret (a public certificate). The
store joins kind's Docker network (the cluster reaches it by name, as it reaches OpenBao) and publishes only on
127.0.0.1. Not done, said plainly: versioning or object lock (SeaweedFS's Write right covers removing versions, and
barman's retention deletes weekly); a real deployment keeps backups in another account or region with object lock,
where the cluster's key can write but not delete. Found by the review: `weed server` also listened on kind's
network with its filer, master and volume ports, and the filer has no auth: any pod could have read or deleted the
backups. Those now bind to the container's loopback (`-ip=127.0.0.1`, the S3 gateway alone outside); the tfstate
store the same. The old in-cluster backups (81 objects, the bucket) were deleted with the user's OK: barman's
retention no longer reached them, so deleted data would have stayed (security class 9).
