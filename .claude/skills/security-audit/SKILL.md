---
name: security-audit
description: Full security audit of searchsvc, as CLAUDE.md "Security audits" defines it (every class, the whole repo, the dependency scan). Use for /security-audit, "full security audit", before a release, or when a lock file changed. Not for a single commit (CLAUDE.md's per-commit check covers that) or a code-quality audit (/ponytail-audit).
---

The procedure lives in CLAUDE.md "Security audits": follow it, don't restate it here.

1. Read `docs/STATUS.md` "Security audits": what past audits found, so a fixed finding that came back is caught.
2. Go through every class in CLAUDE.md "Security audits", one by one, across the whole repo. Done when each class
   has a finding or "checked, nothing found".
3. Run the dependency scan (the commands under "Dependency scan").
4. Reproduce each finding where it's cheap; rank findings by who can trigger them and what they cost.
5. Report in the format "How to run an audit" names, one line per class, no cap on findings. Change no code: ask
   which findings to fix.
6. After the user's answer: fix test-first ("Tests prove the change"), then record the audit (date, classes, findings,
   fixes, dependency results) in `docs/STATUS.md` "Security audits".
