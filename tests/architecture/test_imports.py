"""Architecture rules enforced as tests.

MVP-5: core packages never import `mockworld` (mocks live only at the edge).
DP-5 : an agent never imports another agent (they meet on the database / event bus).
DP-3 : engines are pure — no database, no LLM, no network imports.
"""
import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CORE_PACKAGES = ["contracts", "engines", "agents", "api", "infra", "policy"]


def imports_of(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def py_files(package: str) -> list[Path]:
    return [p for p in (ROOT / package).rglob("*.py") if ".venv" not in p.parts]


@pytest.mark.parametrize("package", CORE_PACKAGES)
def test_core_never_imports_mockworld(package):
    for f in py_files(package):
        bad = {m for m in imports_of(f) if m == "mockworld" or m.startswith("mockworld.")}
        assert not bad, f"{f.relative_to(ROOT)} imports {bad}"


def test_agents_do_not_import_each_other():
    agents = [p.name for p in (ROOT / "agents").iterdir() if p.is_dir() and not p.name.startswith("_")]
    for agent in agents:
        for f in py_files(f"agents/{agent}"):
            others = {m for m in imports_of(f) for a in agents
                      if a != agent and (m == f"agents.{a}" or m.startswith(f"agents.{a}."))}
            assert not others, f"{f.relative_to(ROOT)} imports another agent: {others}"


def test_engines_are_pure():
    forbidden = ("sqlalchemy", "psycopg", "langchain", "langchain_ollama", "langgraph", "httpx", "requests", "infra")
    for f in py_files("engines"):
        bad = {m for m in imports_of(f) if m.split(".")[0] in forbidden}
        assert not bad, f"{f.relative_to(ROOT)} imports {bad}"
