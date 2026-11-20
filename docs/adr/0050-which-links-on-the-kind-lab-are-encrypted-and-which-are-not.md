# 50. Which links on the kind lab are encrypted, and which are not

- Date: 2026-11-12
- Status: Accepted

Stated after the security audit of 2026-11-11 (finding 7; class 15 asks for it). Encrypted and verified: the app to
Elasticsearch and to Kafka (the operators' CAs), Terraform to OpenBao and to its state bucket, ESO to OpenBao. Not:
the services to PgBouncer and Postgres (libpq's default `prefer`: encrypted when offered, the certificate never
checked), to Valkey (its password in clear), to SeaweedFS's S3 (signed requests, the bytes in clear), to Jaeger and
the embeddings service. The lab trusts its pod network: anyone who can watch it already controls a node. A real
deployment either runs a service mesh with mTLS between every pod, or turns each link on (`sslmode=verify-full`
with CNPG's CA, Valkey's TLS port, HTTPS on the S3 gateway). Compose's links are all plain: dev only. Also from the
audit: the OIDC refresh store's AES-GCM now requires the full 16-byte tag (`authTagLength`); it wasn't exploitable
(the blob's layout fixes the tag's position), but Node accepts a 4-byte tag without it.
