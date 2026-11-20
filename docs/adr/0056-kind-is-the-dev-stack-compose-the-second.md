# 56. Kind is the dev stack, compose the second

- Date: 2026-11-12
- Status: Accepted; `kind-up` deploys through Argo CD since 58; kind has SSO since 57

The user's decision: verify on kind first, because it is the closer one to production. Compose can't show a whole
class of bugs, and kind caught them on a single day:
- an overlay's resources without a namespace;
- an ESO store's namespace condition, and OpenBao's token review;
- a chart's RBAC reading every Secret;
- ports a PodMonitor couldn't see;
- a JSON patch dropping two CA volumes;
- an outside service's DNS name;
- a Postgres replica crash-looping for a day.
- **Two commands:** `make kind-up` (build, load, clean the nodes and the build cache, apply, roll; 3-4 minutes, like
  compose's `make up`) and `make kind-e2e` (the three suites through port-forwards, which stop however it ends).
- **Compose stays** for what only it has (`make load-ingest`'s scaled-down settings, the OIDC mock until kind has SSO,
  CI's `e2e.yml`) and before a release. Never both at once: rootless Docker's per-user kernel key quota (200) can't
  hold both stacks' containers. Compose's Postgres alone serves the Postgres test variants.
- CLAUDE.md's Commands, commit rule and Tests say so (the user agreed to the edit).
