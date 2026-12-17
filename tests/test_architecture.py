"""Static dependency rules. Run with python -m pytest tests/test_architecture.py."""

import ast
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
ENTRYPOINTS = ("app.cli", "app.curator", "app.web_api", "app.mcp_server")
TRANSPORTS = ("app.api", "app.mcp", "fastapi", "mcp")
DOMAIN = ("app.activity", "app.index", "app.ingest", "app.curation")
# Rules apply to deferred imports too. Do not route dependencies through the
# original compatibility exports: import the module owning the operation.
RULES = (
    (DOMAIN + ("app.services", "app.db", "app.migrations"), ENTRYPOINTS + TRANSPORTS),
    (DOMAIN, ("app.services", "app.db.make_engine", "app.db.open_database")),
    (("app.activity",), ("app.index", "app.curation", "app.ingest")),
    (("app.index",), ("app.curation", "app.ingest.pipeline")),
    (("app.index.search", "app.index.lexical", "app.index.terms", "app.index.filters"),
     ("app.index.writer",)),
    (("app.api",), ("app.mcp", "app.mcp_server")),
    (("app.mcp",), ("app.api", "app.web_api")),
    (("app.migrations",), ("app.db", "app.services", "app.ingest", "app.curation")),
    (("app",), ("app.index.activity", "app.index.fts", "app.ingest.runtime.set_engine",
                "app.ingest.runtime.get_engine")),
)


def matches(name, prefixes):
    return any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)


def dependencies(tree, package):
    """Resolve absolute, relative and aliased imports, including local imports."""
    deferred = {
        child
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for child in ast.walk(node)
        if isinstance(child, (ast.Import, ast.ImportFrom))
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name, node not in deferred
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield node.lineno, f"{base}.{alias.name}", node not in deferred


def forbidden(source, target):
    return any(matches(source, sources) and matches(target, targets)
               for sources, targets in RULES)


@pytest.fixture(scope="module")
def modules():
    result = {}
    for path in sorted(APP.rglob("*.py")):
        name = ".".join(path.relative_to(APP.parent).with_suffix("").parts)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        result[name.removesuffix(".__init__")] = list(dependencies(tree, name.rpartition(".")[0]))
    return result


def test_dependency_directions(modules):
    violations = [
        f"{module}:{line} imports {target}"
        for module, edges in modules.items()
        for line, target, _ in edges
        if forbidden(module, target)
    ]
    assert not violations, "\n" + "\n".join(violations)


def test_no_import_time_cycles(modules):
    graph = TopologicalSorter()
    for module, edges in modules.items():
        for _, target, eager in edges:
            if not eager:
                continue
            dependency = target if target in modules else target.rpartition(".")[0]
            if dependency in modules and dependency != module:
                graph.add(module, dependency)
    try:
        graph.prepare()
    except CycleError as exc:
        pytest.fail("Import cycle: " + " -> ".join(exc.args[1]))


def test_rules_catch_deferred_and_relative_imports():
    source = """from . import writer as output
def query():
    from ..curation import runner
    import app.web_api as web
"""
    edges = list(dependencies(ast.parse(source), "app.index"))
    assert edges == [(1, "app.index.writer", True), (3, "app.curation.runner", False),
                     (4, "app.web_api", False)]
    assert all(forbidden("app.index.search", target) for _, target, _ in edges)
    assert not forbidden("app.curation.verify", "app.index.lexical.search_chunks")


def test_schema_startup_only_loads_activity_mappings():
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable, "-c",
            """
import asyncio
import sys
import tempfile
from pathlib import Path

from app.db import open_database
from app.models import Base

async def check(path):
    async with open_database(path):
        assert {"tasks", "activities", "usage_log", "errata", "lessons", "scores"} <= Base.metadata.tables.keys()
        assert "app.index.activity" not in sys.modules
        assert {m for m in sys.modules if m.startswith("app.activity.")} == {"app.activity.models"}

with tempfile.TemporaryDirectory() as directory:
    asyncio.run(check(Path(directory) / "activity.db"))
""",
        ],
        check=True,
    )
