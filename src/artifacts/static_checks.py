"""Static checks for artifact metadata lookup scope."""

import ast
from pathlib import Path
from typing import Iterable, List


UNSCOPED_LOOKUP_NAMES = {
    "get_artifact_metadata_by_id",
    "lookup_artifact_metadata_by_id",
    "get_artifact_metadata_unscoped",
    "lookup_artifact_metadata_unscoped",
    "get_metadata_unscoped",
    "lookup_metadata_unscoped",
}


class _UnscopedLookupVisitor(ast.NodeVisitor):
    def __init__(self, path: Path):
        self.path = path
        self.violations: List[str] = []

    def visit_Call(self, node: ast.Call) -> None:
        name = self._call_name(node.func)
        if name in UNSCOPED_LOOKUP_NAMES:
            self.violations.append(f"{self.path}:{node.lineno}: unscoped artifact metadata lookup: {name}")
        self.generic_visit(node)

    def _call_name(self, node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        return ""


def find_unscoped_artifact_lookup_calls(paths: Iterable[Path]) -> List[str]:
    violations: List[str] = []
    for path in paths:
        if path.name == "static_checks.py" or not path.exists():
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        visitor = _UnscopedLookupVisitor(path)
        visitor.visit(tree)
        violations.extend(visitor.violations)
    return violations
