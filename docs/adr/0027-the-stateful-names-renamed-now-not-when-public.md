# 27. The stateful names renamed now, not when public

- Date: 2026-11-05
- Status: Accepted; changes 26

26 kept the stateful names until the platform goes public, to avoid renaming them twice should the name change.
Revisited the same day, with the user: their cost stays near zero until the first production deploy (no data
worth keeping, no Kafka offsets, no real IdP registrations, the dev stack freshly rebuilt under rootless
Docker), and even a second rename stays that cheap until then; waiting would move the rename to its dearest
moment. So: the Kafka groups are `giodat-*` (and the lag alert), the dev JWT issuer/audience `giodat-dev` /
`giodat`, the mock IdP's client ids `giodat-web` / `giodat-admin` / `giodat-operator` and audience `giodat`, the
browser's IndexedDB `giodat-uploads` and sign-in message/channel, the services' login `giodat` in the role
`giodat_app`, the compose project `giodat-dev`. The trademark and domain checks still come before going public.

- **The role is created, not renamed** (migration 011): roles are per cluster while migrations run per database,
  and 008 (applied, so unchangeable) creates `searchsvc_app` in every new database, so a rename collides in the
  second one. 011 creates `giodat_app` with exactly 008's grants; logins move to it; `searchsvc_app` is dropped in a
  later release (expand now, contract later: a running release may still log in through it).
- **Kept:** the migration lock key (a number, `0x5EA2C5`, without the name in it; a new key would let an old and a
  new migration runner run at once), the database name `search` (the search area's database).
- **Correction to 26:** the compose project never followed the directory name; `docker-compose.yml` names it
  (`search-dev` until now).
- The tests that pinned the old names (`test_deploy_config.py`) pin the new ones: a real IdP will have them
  registered, and Kafka keeps offsets by group name.
