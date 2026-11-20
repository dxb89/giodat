# 28. On Kubernetes the extractor is its own pod, not a sidecar

- Date: 2026-11-06
- Status: Accepted

17 planned "a sidecar per extract worker" for production. Checked against Kubernetes, with the user: a pod's
containers share one network namespace and a NetworkPolicy applies to the whole pod, so a sidecar would reach what
`worker-extract` reaches (Kafka, storage, whatever its policy allows): weaker than compose's `network_mode: none`,
the point of 17 and invariant 7. Decided: the extractor runs in **its own pod** with a NetworkPolicy of no egress at
all and ingress only from extract workers on one port: it can't open any connection, the Kubernetes form of "no
network". The transport there is TCP instead of the Unix socket; compose keeps the socket (an extractor-protocol
change, so both are served and the switch is compatible). The rlimit'd child per request, read-only filesystem, no
capabilities, no environment and gVisor (`runsc`, per pod) carry over; "busy" answers and `--concurrency` work as
before (one extractor Deployment can serve several workers, like `--scale worker-extract=N` in compose).

Rejected: a sidecar whose children enter an empty network namespace (needs privileges or unprivileged user
namespaces, often blocked: not portable); a sidecar accepting the weaker isolation.

Built 2026-11-06 (`69c3789`): `EXTRACT_SOCKET` / `--socket` take `tcp://host:port`; the policy was proven in the
minikube sandbox (`deploy/k8s/README.md`).
