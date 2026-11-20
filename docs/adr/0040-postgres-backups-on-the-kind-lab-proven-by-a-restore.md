# 40. Postgres backups on the kind lab, proven by a restore

- Date: 2026-11-11
- Status: Accepted; the backups moved outside the cluster by 51

With the user (design review item 8 named backups and recovery undesigned). CloudNativePG archives the WAL
continuously and takes a daily base backup from the replica into the object store, with its own storage identity
limited to that bucket (Terraform appends it to the app's identities: `seaweedfs/s3.json` stays the app's, compose
takes no backups). First the built-in method; the same day the Barman Cloud plugin (CNPG removes the built-in one in 1.31), with
cert-manager for its TLS: the same bucket and layout, so the earlier archive stayed usable, proven by a new drill. A backup counts only once restored:
the drill restores into a new cluster and compares it with the live one. It found the first base backup useless:
its starting WAL segment was lost while archiving began in the same apply that created the bucket and its identity.
So the rule is a fresh base backup once archiving works, then the drill. Deletion and retention (security class
9): what a delete or a purge removes stays in the backups and the WAL for their retention (7 days), restorable; that
window is the retention setting, documented with it. The bucket is in the cluster's own
SeaweedFS (practice); production backs up outside the cluster's failure domain.
