# 42. Credentials in a secret manager: OpenBao, the External Secrets Operator, Reloader

- Date: 2026-11-11
- Status: Accepted

With the user, to imitate production. The kind lab's Terraform state held every credential in plain text (and the
shell's umask left it readable by every local user); write-only attributes would have kept them out of the state, but
the user chose the production pattern: Terraform holds no secret at all. OpenBao (Vault's open-source fork) runs
outside both the cluster and the dev stack (`deploy/openbao`: TLS from the lab's CA, raft storage, a config-declared
audit log, which OpenBao requires so a token holder can't redirect it) and holds every value in a versioned store.
The External Secrets Operator logs in with its own service account (Kubernetes auth; OpenBao reviews the token with the
cluster's API; read-only policy on `giodat/*`) and makes each Kubernetes Secret, composite ones by template; Reloader
restarts the workloads whose Secret changed. Terraform sets up that plumbing (the Vault provider speaks to OpenBao) and
its old Secret resources were handed over with `removed { destroy = false }`, the values imported from the old file,
so nothing in Postgres or SeaweedFS changed and nothing went down. Rotation is a change in OpenBao alone, proven with
the Elasticsearch search user (6 s to the Secret, 12 s to running pods, the old password refused). Lab shortcuts, said
plainly: one unseal key on disk (production: auto-unseal by a KMS or HSM), the root token in use (production: revoked;
people through the IdP, Terraform with its own role); a later step if wanted. Kafka's passwords stay Strimzi's.
