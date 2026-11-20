# 32. Terraform owns the platform, Kustomize the app

- Date: 2026-11-11
- Status: Accepted; deploying the app replaced by 58 (Argo CD), credentials moved by 42; its "not yet" done by 33-35 and 43

With the user, to imitate production on a local cluster: a 3-node kind cluster (`deploy/terraform/kind.yaml`,
chosen over minikube for its multi-node, disposable clusters) and Terraform (`deploy/terraform/`) for the platform
layer: the namespace, the credentials (from `TF_VAR_*`, never in git; the state holds them, so it's ignored too), the
ingress controller from its official chart. The app stays in Kustomize (`deploy/k8s/base`), applied by Terraform
through the `kbst/kustomization` provider via an overlay (`deploy/k8s/overlays/kind`) that deletes what Terraform
owns: one description of the app, not a second copy in HCL to keep in step. The ingress controller is Traefik:
ingress-nginx (minikube's add-on) was retired upstream in March 2026, and Traefik reads our Ingress unchanged but for
the class. Not yet: the shared services through operators (Elasticsearch through ECK first, then Postgres, Kafka),
one practice step each; remote state. The storage keys moved to Terraform too (the user's call): it reads who may do
what from the committed `seaweedfs/s3.json` (compose's file: one source of truth for the permissions) and puts each
secret key from `TF_VAR_storage_secret_keys` in; the access keys are ids and stay.
The cluster is made with the kind CLI, not Terraform: in production an infra layer (EKS etc.) would make it, and only
the providers' block would change.
