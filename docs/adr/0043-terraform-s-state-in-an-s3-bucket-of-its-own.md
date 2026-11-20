# 43. Terraform's state in an S3 bucket of its own

- Date: 2026-11-11
- Status: Accepted

With the user, after 42 took every credential out of the state. A local `terraform.tfstate` lives on one machine,
has no history and no lock: two runs at once corrupt it, a bad apply can't be undone. Production keeps it in a
versioned, locked cloud bucket; the lab imitates that with its own SeaweedFS (`deploy/tfstate`), outside the cluster
(the state describes it: it can't live inside it) and outside compose (its lifecycle is the dev stack's, `make down`
removes its volumes). The S3 backend's lock file (`use_lockfile`, S3 conditional writes) replaces DynamoDB; SeaweedFS
4.50 supports it, versioning and per-bucket keys (each checked before the move). HTTPS with its own certificate on
127.0.0.1; an admin key only for setup and a Terraform key for the bucket. Its limit, said plainly: SeaweedFS has no
action finer than Write, so Terraform's key can switch versioning off (on AWS a bucket policy forbids it); setup.sh
re-enables and checks it. Moved with `terraform init -migrate-state`: 23 resources, the plan unchanged.
