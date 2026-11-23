# 66. The deploy tests check the rendered kind overlay

- Date: 2026-11-23
- Status: Accepted

`test_deploy_config.py` read the kind overlay's base and its patches apart, with its own reading of which patch
selects which object and which deletes one: a small copy of kustomize. Where the copy and kustomize disagreed, the
tests checked something kind doesn't run. It happened: a rule taking any patch that mentioned "deleted" for a delete
made the hardening test skip api, api-internal, web, admin-web and operator-web (fixed 2026-11-23, before this). And
a patch that loosened a pod (say `allowPrivilegeEscalation: true` on api) passed, since the tests read the base.

Common practice for Kustomize and Helm repositories is to test the rendered output. The tests now render the overlay
once per run with kustomize itself (`kustomize build --load-restrictor LoadRestrictionsNone`, as Argo CD does) and
check the 109 objects it applies: credentials, hardening and Pod Security, images and pull policy, Argo's hooks and
waves, the edge, the Elasticsearch, Kafka and Redis logins. Tests about the base itself (hardened before any overlay)
keep reading the base, and learn what kind deletes from the render.

- **Version:** Argo CD v3.6.1's own kustomize, v5.8.3, run as its pinned image (`KUSTOMIZE_IMAGE`, version and
  digest; Renovate reads it). Bump it with Argo CD, so the tests render what Argo renders.
- **Through Docker**, as the tests' Postgres (`tests/pgfixture.py`): ~1 s a run, no tool installed. Without Docker
  the tests that read the render skip; `GIODAT_REQUIRE_KUSTOMIZE=1` fails them instead (the pre-push hook sets it).
  An overlay kustomize refuses always fails. The base's own checks don't need the render (the overlay's deletes are
  read from its `$patch: delete`s, and a test checks those against the render).
- **CI:** its unit job runs in a container without Docker, so it doesn't require the render yet (STATUS, the CI
  runner): there it needs the runner's Docker socket or a pinned, checksummed kustomize binary.
- A production overlay is rendered the same way.
