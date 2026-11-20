# 26. Platform decisions

- Date: 2026-11-05
- Status: Accepted; settles 21; the stateful names' timing changed by 27

Decided with the user, one question at a time:

- **Committed, in steps.** The rename happens now (it gets dearer with every deploy); the core splits into areas
  only when the first product feature needs it (YAGNI).
- **The name.** "Giodat" is the platform; search becomes one area inside it. The package becomes `giodat`
  (`python -m giodat`, `@giodat/shared`, `giodat_*` metrics); when the areas split, search moves to
  `giodat/search/`. Renamed in two layers: the code now; the stateful names once, when the platform goes public.
  Stateful means something outside the code holds the name: the Postgres role and login (an applied migration
  created them), Kafka consumer groups (their offsets) and the alert matching them, the OIDC client ids and the
  access tokens' audience `searchsvc` (registered at the IdP), the dev JWT issuer/audience (the API and the web apps
  that sign dev tokens must agree on them), the migration lock key (old and new runners must take the same lock), the
  browser's IndexedDB name (resumable uploads) and sign-in message/channel (open tabs and their popups), and the
  compose project (its volumes; it follows the directory name). Facts at the time: free on
  PyPI and npm (incl. the `@giodat` scope), the GitHub user `giodat` taken (dormant since 2020; an org such as
  `giodat-hq` is free), the .com/.io/.dev/.app domains without DNS; trademarks and domain registration are the
  user's to check before going public.
- **Tests for new areas:** their repositories are tested against Postgres only (the temporary-database fixture);
  the core keeps its memory twins (invariant 9 applies to the core). A twin can be added later if one is needed.
- **SQL for new areas:** hand-written SQL by default; SQLAlchemy Core (not the ORM) where a query is dynamic,
  inside that area's Postgres adapter, adopted with the first such query. Migrations stay plain SQL files with
  today's runner (no Alembic: never two migration tools). Security class 7 then also covers Core (values always
  bound, no `text()` with values).
- **Tenants and identity are shared** across products: one customer, one login, one quota, one audit log.
  Identity becomes a platform area every other area uses.
- **One owner per asset.** The files area (later "assets" or the catalog) owns an asset's record, versions,
  metadata and bytes' lifecycle; search's index, renditions and generated content derive from it through events
  and its public methods. Why: quota, endings (`ending.py`) and `current_version` join record and bytes in one
  transaction. Renditions get their own records, owned by the asset's area. Whether "asset" replaces the
  glossary's "file" is decided with the first DAM spec.
