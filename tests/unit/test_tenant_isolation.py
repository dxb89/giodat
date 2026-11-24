"""Tenant isolation over the repositories (design review 2026-11-19, item 1): every tenant shares one Postgres with no
row-level security, so what keeps tenants apart is each query's own tenant filter. Every repository method that
takes a tenant or a list of ids is asked, as a second tenant, about the first tenant's data, and must find nothing;
a new such method fails here until it is checked too."""
import ast
import time
from decimal import Decimal
from pathlib import Path

from helpers import drain, upload

from giodat.domain import Adjustment, AuditEvent, ClosedPeriod, Share, User

ROOT = Path(__file__).resolve().parents[2]
ALICE = User("alice", "acme", email="alice@acme.com", name="Alice")
BOB = User("bob", "acme", email="bob@acme.com", name="Bob")
EVE = User("eve", "evilcorp", email="eve@evil.com", name="Eve")

# checked below, as the other tenant
CHECKED = {"reserved_bytes", "live_versions", "find_account_by_email", "visible_file_ids", "share_roles", "list_files",
           "list_accounts", "tenant_stats", "list_ai_tokens", "list_seats", "list_usage", "list_audit",
           "get_billing_period", "list_adjustments", "mark_billing_pushed", "list_billing_periods"}
# keyed by the tenant's own id (the caller's, from its identity), or records by id whose caller checks the tenant
# (get_latest_many: uploads.batch_status, inline): nothing to filter
EXEMPT = {"get_tenant", "create_tenant", "update_tenant", "get_latest_many"}


def _scoped_port_methods() -> set[str]:
    tree = ast.parse((ROOT / "giodat/ports.py").read_text())
    return {f.name for c in tree.body if isinstance(c, ast.ClassDef) and c.name.endswith("Repo")
            for f in c.body if isinstance(f, ast.FunctionDef)
            if {a.arg for a in f.args.posonlyargs + f.args.args + f.args.kwonlyargs}
            & {"tenant_id", "tenant", "file_ids", "keys"}}


def test_every_repository_method_taking_a_tenant_or_ids_is_checked_for_isolation():
    assert _scoped_port_methods() == CHECKED | EXEMPT


def test_another_tenant_finds_nothing_of_the_first_tenants_data(c):
    for u in (ALICE, BOB, EVE):
        c.identity.resolve(u)
    a = [upload(c, ALICE, f"{n}.txt", f"acme's document {n}".encode())["file_id"] for n in ("one", "two")]
    drain(c)   # indexed: visible to their owner
    c.repo.add_share(Share(a[0], BOB.user_id, granted_by="alice", role="editor"))
    now = time.time()
    for action, details in (("search", {}), ("ask", {"tokens": 30, "model": "m", "input_tokens": 20,
                                                       "output_tokens": 10})):
        c.repo.add_audit(AuditEvent("acme", "alice", action, file_id=a[0], details=details, created_at=now))
    day = c.usage.today()
    c.repo.rollup_usage(day, snapshot=True)
    period = day.strftime("%Y-%m")
    c.repo.close_billing_period(ClosedPeriod("acme", "2026-10", now, 1, Decimal("0.001"), {"m": (20, 10)},
                                             ["alice"], [None]))
    c.repo.add_adjustment(Adjustment("acme", "2026-10", "seats", Decimal("1.000"), "credit", "ops", now))
    d = day.isoformat()

    assert c.repo.reserved_bytes("evilcorp") == 0
    assert c.repo.live_versions([("evilcorp", a[0], 1)]) == set()
    assert c.repo.find_account_by_email("evilcorp", ALICE.email) is None
    assert c.repo.share_roles("eve", a) == {} and c.repo.share_roles("bob", a) == {a[0]: "editor"}
    # the tenant filter alone: acme's own user asked under another tenant, and a share across tenants (the service
    # refuses one; written here straight to the repo) still shows evilcorp nothing
    c.repo.add_share(Share(a[1], "eve", granted_by="alice", role="viewer"))
    assert set(c.repo.visible_file_ids("acme", "eve", a)) == {a[1]}   # the share is there: the tenant filter hides it
    for tenant, user in (("evilcorp", "eve"), ("evilcorp", "alice")):
        assert c.repo.visible_file_ids(tenant, user, a) == {}, user
        for scope in ("all", "mine", "shared"):
            assert c.repo.list_files(tenant, user, scope=scope) == [], (user, scope)
    assert [x.user_id for x in c.repo.list_accounts("evilcorp")] == ["eve"]
    stats = c.repo.tenant_stats("evilcorp")
    assert (stats["files"], stats["versions"], stats["users_active"], stats["storage_bytes"]) == (0, 0, 1, 0)
    assert c.repo.list_ai_tokens("evilcorp", d, d) == {}
    assert c.repo.list_seats("evilcorp", period) == []
    assert all((r.tenant_id, r.uploads, r.searches, r.asks, r.files, r.storage_bytes) == ("evilcorp", 0, 0, 0, 0, 0)
               for r in c.repo.list_usage("evilcorp", d, d))
    assert all(e.tenant_id == "evilcorp" for e in c.repo.list_audit("evilcorp"))
    assert not any(e.actor_id == "alice" for e in c.repo.list_audit("evilcorp"))
    assert c.repo.get_billing_period("evilcorp", "2026-10") is None
    assert c.repo.list_adjustments("evilcorp", "2026-10") == []
    assert c.repo.list_billing_periods("evilcorp") == []
    c.repo.mark_billing_pushed("evilcorp", "2026-10", now)   # a write: it must not mark acme's period
    acme = c.repo.get_billing_period("acme", "2026-10")
    assert acme is not None and acme.pushed_at is None
    # and the first tenant still sees its own (the checks above aren't empty by accident)
    assert set(c.repo.visible_file_ids("acme", "alice", a)) == set(a)
    assert c.repo.list_ai_tokens("acme", d, d) == {"m": (20, 10)} and c.repo.list_seats("acme", period)
    assert c.repo.list_adjustments("acme", "2026-10") and c.repo.find_account_by_email("acme", ALICE.email)
    assert c.repo.live_versions([("acme", a[0], 1)]) == {("acme", a[0], 1)}
    assert any(e.actor_id == "alice" for e in c.repo.list_audit("acme"))
