# 54. Monitoring on kind: kube-prometheus-stack, compose's rules

- Date: 2026-11-12
- Status: Accepted

Kind had no Prometheus: none of the alert rules (outages, stuck stages, the security signals, `BillingPushBehind`)
could fire there. The user chose the full kube-prometheus-stack (the usual production shape: the operator,
Prometheus, Alertmanager, Grafana, kube-state-metrics, node-exporter; metrics-server beside it) over a plain
Prometheus. Decisions:
- **One set of rules:** kind loads `observability/alerts.yml` as it is (compose's file); kind's scrapes carry
  compose's job names, so the rules' selectors match on both (a deploy test pins both). Where Kubernetes differs, the
  rule says so in the same file: `WorkerDown` adds kube-state-metrics' available replicas (no pod, no target), a half
  that matches nothing on compose.
- **Consumer lag:** Strimzi's own Kafka Exporter (its credentials) instead of a second exporter with a KafkaUser.
- **Exposure:** no route; port-forwards only. The metrics port answers Prometheus's pods only, and inside `monitoring`
  only Prometheus, Alertmanager and Grafana open connections (Alertmanager's API has no login: a pod that reached it
  could silence the security alerts). Grafana's chart wanted a ClusterRole reading Secrets everywhere: a Role in
  `monitoring` instead (class 13, found by the review).
- **Where alerts go:** email, as a team would get it; in the lab a mail catcher (Mailpit) stands in for the mailbox. A
  real deployment: an SMTP relay over TLS, and a pager for `severity: page`.
- **Not yet:** kind's control-plane components aren't scraped (bound to localhost).
