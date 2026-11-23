# 64. The audit log keeps a year, whatever the app asks

- Date: 2026-11-23
- Status: Accepted; built by migrations 023-025 (025: the month tables, which 024 missed)

The app role could delete any audit row (`DELETE` on `audit_events`, migration 013), and the month drop took any
cutoff its caller passed: a compromised API or worker could erase the history an investigation needs, today's
included (STATUS "Audit retention", security classes 16 and 17). Common practice: the database enforces a minimum
retention that the application can't lower, and only a privileged path purges.

Decided: Postgres keeps every audit row for at least 365 days (the user's choice, against 90 and 400; PCI DSS keeps
12 months). The purge and the month drop run only through owner-defined `SECURITY DEFINER` functions that refuse a
cutoff younger than the floor whoever calls them (migration 023); the app role's plain `DELETE` goes in the next
migration, once no running code uses it (invariant 16: expand, then contract). `AUDIT_RETENTION_S` below the floor
is refused at start (`config.AUDIT_RETENTION_MIN_S`, the same number: a test checks). Lowering the floor takes a
migration, which only the schema owner runs.

Consequences: retention can be shortened to a year, not below, without a migration; the memory repo refuses the same
cutoffs (invariant 9); a test that needs old audit rows dates them past the floor.
