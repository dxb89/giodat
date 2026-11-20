# 35. Kafka through Strimzi on the kind lab

- Date: 2026-11-11
- Status: Accepted; users, TLS and topics done by 41; three brokers tried and reverted by 60

With the user (the last of the agreed operators for now): Strimzi runs Kafka 4.2.1 as one KRaft node, compose's
shape. Its custom resources live in a small chart in the repo (`deploy/terraform/charts/kafka`) that Terraform
installs with `helm_release`, because `kubernetes_manifest` needs the CRDs at plan time, before the operator exists.
As with Postgres (whose Service now names CNPG's `giodat-pg-rw`, after the review: a DNS alias for a stable Service IP rather than the pod's
own through DNS), the overlay makes `kafka` a name for Strimzi's bootstrap Service, so the app's settings stay. Kafka
4 dropped old protocol versions; our clients (librdkafka 2.x, the 3.8 CLI in init-topics) are new enough. Not yet:
users and TLS on Kafka, topics as `KafkaTopic`, three brokers.
