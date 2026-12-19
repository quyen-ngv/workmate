"""Which package of mimions may import which (AO-12): the inner layers never import the outer ones."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

SRC = Path(__file__).parent.parent / "src" / "mimions"

# package → the only mimions packages it may import (itself included)
ONLY = {
    "domain": ("domain",),
    "core": ("domain", "core"),
    "store": ("domain", "store"),
    "security": ("domain", "store", "security"),
}
# package → the mimions packages and modules it must not import
NEVER = {"services": ("engine", "runtimes", "tools", "channels", "web", "app")}

# Imports that break the rules above and were left as they are (AO-12 report): (file under src/mimions, module).
KNOWN = {
    ("security/policy.py", "mimions.tools.registry"),
    ("services/approvals_recheck.py", "mimions.engine.gate"),
    ("services/checks.py", "mimions.engine.workspace"),
    ("services/crosscheck.py", "mimions.runtimes.base"),
    ("services/crosscheck.py", "mimions.tools.code_tools"),
    ("services/crosscheck.py", "mimions.tools.registry"),
    ("services/doctor.py", "mimions.runtimes.kiro_acp"),
    ("services/merges.py", "mimions.engine.workspace"),
    ("services/review.py", "mimions.runtimes.base"),
    ("services/runs.py", "mimions.engine.activity"),
    ("services/sources.py", "mimions.tools.registry"),
    ("services/stages.py", "mimions.engine.workspace"),
    ("services/stages.py", "mimions.tools.atlassian_tools"),
    ("services/stages.py", "mimions.tools.registry"),
    ("services/ui_preview.py", "mimions.engine.browser"),
    ("services/ui_preview.py", "mimions.engine.workspace"),
    ("services/workspace_care.py", "mimions.engine.workspace"),
}


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _runtime_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Every node except the body of `if TYPE_CHECKING:` (those imports never run)."""
    yield node
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.If) and _is_type_checking(child.test):
            for other in child.orelse:
                yield from _runtime_nodes(other)
        else:
            yield from _runtime_nodes(child)


def _modules(node: ast.AST, path: str) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if not isinstance(node, ast.ImportFrom):
        return []
    if node.level:
        package = ["mimions", *path.split("/")[:-1]]
        base = ".".join(package[: len(package) - node.level + 1])
        return [f"{base}.{node.module}" if node.module else base]
    if node.module == "mimions":
        return [f"mimions.{alias.name}" for alias in node.names]
    return [node.module or ""]


def _breaks(path: str, module: str) -> bool:
    if not module.startswith("mimions."):
        return False
    package, target = path.split("/")[0], module.split(".")[1]
    if package in ONLY:
        return target not in ONLY[package]
    return target in NEVER.get(package, ())


def _violations(root: Path) -> set[tuple[str, str]]:
    found = set()
    for file in root.rglob("*.py"):
        path = file.relative_to(root).as_posix()
        for node in _runtime_nodes(ast.parse(file.read_text(encoding="utf-8"))):
            found.update((path, module) for module in _modules(node, path) if _breaks(path, module))
    return found


def _write(root: Path, path: str, code: str) -> None:
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(code, encoding="utf-8")


def test_ac4_the_source_tree_breaks_no_layer_rule_beyond_the_known_exceptions() -> None:
    unexpected = _violations(SRC) - KNOWN

    assert unexpected == set()


def test_ac4_every_known_exception_still_matches_an_import() -> None:
    stale = KNOWN - _violations(SRC)

    assert stale == set()


def test_ac4_services_importing_engine_is_a_violation(tmp_path: Path) -> None:
    _write(tmp_path, "services/merges.py", "from mimions.engine.workspace import branch_name\n")

    found = _violations(tmp_path)

    assert found == {("services/merges.py", "mimions.engine.workspace")}


def test_ac4_an_import_inside_a_function_counts(tmp_path: Path) -> None:
    _write(tmp_path, "domain/rules.py", "def tool():\n    from mimions.tools.registry import tool_def\n    return tool_def\n")

    found = _violations(tmp_path)

    assert found == {("domain/rules.py", "mimions.tools.registry")}


def test_ac4_an_import_under_type_checking_does_not_count(tmp_path: Path) -> None:
    _write(tmp_path, "services/billing.py", "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from mimions.web.app import Office\n")

    found = _violations(tmp_path)

    assert found == set()


@pytest.mark.parametrize(
    ("path", "unexpected"),
    [
        ("services/review.py", set()),
        ("services/billing.py", {("services/billing.py", "mimions.runtimes.base")}),
    ],
)
def test_ac4_a_known_exception_allows_only_its_own_file(tmp_path: Path, path: str, unexpected: set[tuple[str, str]]) -> None:
    _write(tmp_path, path, "from mimions.runtimes.base import GateDecision\n")

    found = _violations(tmp_path) - KNOWN

    assert found == unexpected
