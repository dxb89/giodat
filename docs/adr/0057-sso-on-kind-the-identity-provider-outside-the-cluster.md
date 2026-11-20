# 57. SSO on kind: the identity provider outside the cluster

- Date: 2026-11-12
- Status: Accepted

Kind signed people in with the dev login only, so production's sign-in and token refresh were never exercised there.
- **The IdP outside the cluster**, as a real one is (`deploy/oidc`): compose's mock (oidc/config.json: `default`
  for the customers' IdP, `staff` for the company's), on kind's network as `oidc.localhost` and on 127.0.0.1:8090. The
  browser and the pods use the same URL: the issuer in a token is the URL it was asked through. Plain HTTP as
  compose's mock (a real IdP: HTTPS, public certificate).
- **One switch, `var.sso`** (`auth.tf`): an `auth-<app>` ConfigMap per app, its dev-login values or its IdP's; the
  overlay removes the base's own values for those settings (an `env` entry would win). Invariant 11 holds in one map,
  `issuer_of`: api, web and admin-web trust `default`, api-internal and operator-web only `staff` (user ids prefixed
  `staff-`); a deploy test pins it. The web apps' client secrets come from OpenBao (`oidc`).
- **Off by default:** the stack tests sign in with the dev login. `make kind-oidc-refresh-check` (sso on): two web
  pods behind a throwaway round-robin balancer keep a user signed in across rotations, one refresh at the IdP each.
