# 39. CI jobs run on a disposable VM, never a developer's machine

- Date: 2026-11-11
- Status: Accepted

With the user, before others open pull requests: `e2e.yml` ran in host mode on the dev VM (the developer's user,
their Docker, borrowing the dev stack), and `ci.yml` in containers on the dev VM's Docker, so a pull request's code
ran on the developer's machine. The standard shape instead: a separate runner VM (`deploy/ci-runner`) built from a
cloud-init file with every download pinned by checksum, offering both workflows' labels (`e2e-vm` on the VM,
`ubuntu-latest` in a container); it registers for one job (`--ephemeral`), deletes the registration token before the
job runs, powers off when done, and the host's loop restores the clean snapshot before the next. A job can't steal a
secret (none are left), can't leave something for the next job, and reaches only Gitea and the internet. `e2e.yml`
runs its own stack (project `giodat-ci`) and removes it. Chosen over Docker-in-Docker on the dev VM (the user's call):
a VM boundary, and the stack's own Docker without nesting. Written but not built or tested yet, at the user's
request; a static test keeps the workflows on the runner's labels and every download checksummed.
