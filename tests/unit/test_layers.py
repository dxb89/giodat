"""The layered architecture, checked from the import graph (CLAUDE.md "Layered architecture").

entry points (api, __main__) -> bootstrap (picks adapters) -> services -> ports <- adapters
                                                                       -> domain (pure)
Static: parses every module with `ast`, imports inside functions and TYPE_CHECKING blocks included.
"""
import ast
import sys
from pathlib import Path

PKG = Path(__file__).resolve().parents[2] / "searchsvc"
DOMAIN = {"domain", "messages", "prompting"}
SHARED = {"config", "obs", "metrics"}  # cross-cutting, dependency-free
ENTRY = {"api", "__main__", "bootstrap", "migrate"}  # wiring, transport, tooling
THIRD_PARTY_ALLOWED = {"auth": {"jwt"}}  # verifying tokens is auth's job
STD = set(sys.stdlib_module_names) | {"__future__"}


def _imports() -> dict[str, set[str]]:
    graph: dict[str, set[str]] = {}
    for f in PKG.rglob("*.py"):
        name = ".".join(f.relative_to(PKG).with_suffix("").parts)
        if name.endswith("__init__"):
            continue
        here = name.split(".")[:-1]
        found: set[str] = set()
        for node in ast.walk(ast.parse(f.read_text())):
            if isinstance(node, ast.Import):
                found |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                base = here[: len(here) - node.level + 1] if node.level else []
                mod = ".".join(base + ([node.module] if node.module else []))
                if node.level and not node.module:  # from . import metrics
                    found |= {f"searchsvc.{'.'.join(base + [a.name])}".replace("searchsvc..", "searchsvc.")
                              for a in node.names}
                else:
                    found.add(f"searchsvc.{mod}" if node.level else mod)
        graph[name] = found
    return graph


GRAPH = _imports()


def internal(name: str) -> set[str]:
    return {i.removeprefix("searchsvc.") for i in GRAPH[name] if i.startswith("searchsvc.")}


def external(name: str) -> set[str]:
    return {i.split(".")[0] for i in GRAPH[name] if not i.startswith("searchsvc") and i.split(".")[0] not in STD}


def test_the_domain_is_pure():
    for m in DOMAIN:
        assert internal(m) <= DOMAIN | {"ports"}, (m, internal(m))  # messages builds port types
        assert not external(m), (m, external(m))


def test_ports_depend_only_on_the_domain():
    assert internal("ports") <= DOMAIN | {"config"}, internal("ports")
    assert not external("ports")


def test_services_never_touch_adapters_or_infrastructure():
    services = [m for m in GRAPH if not m.startswith("adapters.") and m not in ENTRY | DOMAIN | SHARED | {"ports"}]
    assert {"uploads", "pipeline", "search", "finalizer", "ask"} <= set(services)  # the scan sees them
    for m in services:
        assert not {i for i in internal(m) if i.startswith("adapters")}, (m, "imports an adapter")
        assert external(m) <= THIRD_PARTY_ALLOWED.get(m, set()), (m, external(m))


def test_adapters_depend_only_downwards():
    allowed = DOMAIN | SHARED | {"ports"}
    for m in (m for m in GRAPH if m.startswith("adapters.")):
        assert {i for i in internal(m) if not i.startswith("adapters.")} <= allowed, (m, internal(m))


def test_only_the_composition_root_picks_adapters():
    users = {m for m in GRAPH if not m.startswith("adapters.") and any(i.startswith("adapters") for i in internal(m))}
    assert users <= {"bootstrap", "__main__"}, users


def test_no_import_cycles():
    state: dict[str, int] = {}

    def visit(m: str, path: list[str]) -> None:
        state[m] = 1
        for nxt in internal(m) & set(GRAPH):
            assert state.get(nxt) != 1, "import cycle: " + " -> ".join(path[path.index(nxt):] + [nxt])
            if not state.get(nxt):
                visit(nxt, path + [nxt])
        state[m] = 2

    for m in sorted(GRAPH):
        if not state.get(m):
            visit(m, [m])
