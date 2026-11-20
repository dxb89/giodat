# 33. Elasticsearch through ECK, security on, one user per job

- Date: 2026-11-11
- Status: Accepted

With the user: Elasticsearch ran with security off everywhere, so any process that could reach it read every
tenant's chunks; Postgres's access re-check (invariant 3) protects the app's answers, not the index. On the kind lab
the ECK operator now runs it (Terraform, Elastic's charts) with security on, and each job has its own user limited
to the chunk indices (invariant 7b): search for the APIs, index, acl and deleter for those workers, admin for index
setup and `reindex`. The app gained `ES_USERNAME`/`ES_PASSWORD` (empty: no auth, so compose is unchanged), and one
place builds every Elasticsearch client (`Container.elastic_index`) so a reindex target can't miss them. Separate
settings rather than credentials in `ES_URL`: URLs end up in error messages. HTTP TLS followed the same day: ECK's
own CA signs the certificate (it also names our `elasticsearch` Service), the pods mount the CA and `ES_CA_CERT`
points the client at it (checked at start; verification is never switched off). Compose has security on as well
(plain HTTP, dev passwords): `init-es` creates the roles from `es/roles.json`, the file Terraform reads too, and the
users; one definition of who may do what.
