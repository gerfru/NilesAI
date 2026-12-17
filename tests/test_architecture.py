"""Architecture fitness functions for the runtime dependency graph."""

import ast
import re
from collections import Counter
from graphlib import TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "src" / "niles"
LEGACY_SQL = {
    "actions.notion": 1,
    "jobs.briefing": 1,
    "sync.caldav": 3,
    "sync.carddav_manager": 14,
    "sync.manager": 10,
    "sync.notion": 3,
    "sync.notion_embeddings": 7,
}
LEGACY_DRIVERS = {
    "actions.notion",
    "sync.caldav",
    "sync.carddav",
    "sync.carddav_manager",
    "sync.manager",
    "sync.notion",
    "sync.notion_embeddings",
    "sources.web._calendar",
    "sources.web._vikunja",
    "sources.web._whatsapp",
}
LEGACY_ROUTERS = {
    "_admin",
    "_auth",
    "_briefing",
    "_calendar",
    "_chat",
    "_contacts",
    "_core",
    "_notion",
    "_projects",
    "_settings",
    "_signal",
    "_weather",
    "_whatsapp",
}


def is_store(module: str) -> bool:
    return module.endswith("_store") or module in {"memory.store", "memory.history"}


def is_query(call: ast.Call) -> bool:
    if not isinstance(call.func, ast.Attribute):
        return False
    if call.func.attr not in {"fetch", "fetchrow", "fetchval", "execute", "executemany", "fetchmany"}:
        return False
    receiver = call.func.value
    name = receiver.attr if isinstance(receiver, ast.Attribute) else getattr(receiver, "id", "")
    if name.lstrip("_") in {"pool", "conn", "connection", "db"}:
        return True
    query = call.args[0] if call.args else next((kw.value for kw in call.keywords if kw.arg == "query"), None)
    if isinstance(query, ast.JoinedStr) and query.values:
        query = query.values[0]
    return isinstance(query, ast.Constant) and bool(
        re.match(r"\s*(SELECT|INSERT|UPDATE|DELETE|WITH|CREATE|ALTER|DROP|TRUNCATE)\b", str(query.value), re.I)
    )


class RuntimeImports(ast.NodeVisitor):
    def __init__(self, package: str, modules: set[str]):
        self.package = package
        self.modules = modules
        self.imports: set[str] = set()

    def visit_If(self, node: ast.If):
        if ast.unparse(node.test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}:
            for statement in node.orelse:
                self.visit(statement)
        else:
            self.generic_visit(node)

    def visit_Import(self, node: ast.Import):
        self.imports.update(alias.name for alias in node.names)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        base = resolve_name("." * node.level + (node.module or ""), self.package)
        for alias in node.names:
            target = f"{base}.{alias.name}"
            self.imports.add(target if target in self.modules else base)


@pytest.fixture(scope="module")
def modules():
    result = {}
    for path in ROOT.rglob("*.py"):
        name = ".".join(path.relative_to(ROOT.parent).with_suffix("").parts)
        module = name.removesuffix(".__init__")
        package = name.rpartition(".")[0]
        result[module] = (package, ast.parse(path.read_text(), filename=str(path)))
    return result


def test_data_access_boundary(modules):
    queries = Counter()
    drivers = set()
    for name, (package, tree) in modules.items():
        module = name.removeprefix("niles.")
        if is_store(module) or module in {"migrate", "startup"}:
            continue
        imports = RuntimeImports(package, set(modules))
        imports.visit(tree)
        if module != "cli" and any(target.split(".")[0] == "asyncpg" for target in imports.imports):
            drivers.add(module)
        queries.update(module for node in ast.walk(tree) if isinstance(node, ast.Call) and is_query(node))
    assert dict(queries) == LEGACY_SQL, "Move new SQL to Stores; remove obsolete exceptions after migration"
    assert drivers == LEGACY_DRIVERS


def test_runtime_imports(modules):
    graph = {}
    for name, (package, tree) in modules.items():
        visitor = RuntimeImports(package, set(modules))
        visitor.visit(tree)
        deps = visitor.imports.intersection(modules) - {name}
        if is_store(name.removeprefix("niles.")):
            assert not {
                dep for dep in deps if dep.startswith(("niles.actions", "niles.agent", "niles.sources", "niles.main"))
            }, name
        if name.startswith("niles.actions."):
            assert not {dep for dep in deps if dep.startswith(("niles.sources", "niles.main"))}, name
        # Handlers import the registry that registers them via package initialization.
        if name.startswith("niles.agent.tools."):
            deps.discard("niles.agent.tools")
        graph[name] = deps
    TopologicalSorter(graph).prepare()


def test_web_dependencies(modules):
    direct = set()
    for name, (_, tree) in modules.items():
        if not name.startswith("niles.sources.web.") or name == "niles.sources.web._deps":
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "state"
                and (ast.unparse(node.value) == "app" or ast.unparse(node.value).endswith(".app"))
            ):
                direct.add(name.removeprefix("niles.sources.web."))
    assert direct == LEGACY_ROUTERS, "Use Depends providers; remove migrated routers from the exceptions"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("self._pool.fetchrow(sql, user_id)", True),
        ("client.execute(query='UPDATE contacts SET email = $1')", True),
        ("command.execute(event)", False),
        ("adapter.fetch('https://example.org')", False),
    ],
)
def test_query_detection(source, expected):
    assert is_query(ast.parse(source, mode="eval").body) is expected


def test_relative_imports_and_typing_only_dependencies():
    visitor = RuntimeImports("niles.sync", {"niles.contact_store"})
    visitor.visit(ast.parse("from .. import contact_store\nif TYPE_CHECKING:\n    import asyncpg"))
    assert visitor.imports == {"niles.contact_store"}
