"""AST-based architecture, layering, type-annotation, and zero-dependency quality gates."""
from __future__ import annotations

import ast
from typing import Dict, List, Set
import unittest

from helpers import ROOT

PKG_DIR = ROOT / "src" / "devstatus"
MAX_MODULE_LINES = 700

# Strict acyclic flat-package layering: every internal import must satisfy LAYER[target] < LAYER[importer].
MODULE_LAYERS: Dict[str, int] = {
    "__init__": 0,
    "errors": 1,
    "models": 2,
    "atomic": 2,
    "policy": 2,
    "git_ops": 2,
    "cache": 2,
    "store": 3,
    "journal_replay": 3,
    "workspace": 4,
    "specs": 4,
    "evidence": 4,
    "journal": 4,
    "acceptance": 5,
    "snapshots": 5,
    "verify": 6,
    "tasks": 7,
    "handoff": 8,
    "guard": 8,
    "impact": 8,
    "hosts": 9,
    "migration": 9,
    "records": 9,
    "commands": 10,
    "cli": 11,
}

ALLOWED_STDLIB_MODULES: Set[str] = {
    "__future__",
    "argparse",
    "contextlib",
    "copy",
    "dataclasses",
    "datetime",
    "fcntl",
    "functools",
    "hashlib",
    "json",
    "os",
    "pathlib",
    "re",
    "secrets",
    "shlex",
    "shutil",
    "signal",
    "sqlite3",
    "stat",
    "subprocess",
    "sys",
    "time",
    "typing",
    "unicodedata",
    "urllib",
}


def _contains_pipe_union(annotation_node: ast.AST) -> bool:
    for sub in ast.walk(annotation_node):
        if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
            return True
    return False


class CodeQualityAndArchitectureTests(unittest.TestCase):
    def test_pep561_typed_marker_and_module_inventory(self) -> None:
        self.assertTrue((PKG_DIR / "py.typed").is_file(), "Missing PEP 561 py.typed marker")
        discovered = {p.stem for p in PKG_DIR.glob("*.py")}
        self.assertEqual(
            discovered,
            set(MODULE_LAYERS.keys()),
            f"Update MODULE_LAYERS when adding/removing modules: diff={discovered ^ set(MODULE_LAYERS.keys())}",
        )

    def test_strict_acyclic_layering_and_zero_third_party_deps(self) -> None:
        for py_file in sorted(PKG_DIR.glob("*.py")):
            mod_name = py_file.stem
            src_layer = MODULE_LAYERS[mod_name]
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertIn(
                            top,
                            ALLOWED_STDLIB_MODULES,
                            f"{py_file.name} imports non-stdlib module '{alias.name}'",
                        )
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0:
                        self.assertIsNotNone(node.module)
                        top = (node.module or "").split(".")[0]
                        self.assertIn(
                            top,
                            ALLOWED_STDLIB_MODULES,
                            f"{py_file.name} imports non-stdlib module '{node.module}'",
                        )
                    else:
                        self.assertEqual(node.level, 1, f"Unexpected deep relative import in {py_file.name}")
                        targets: List[str] = [node.module] if node.module else ["__init__"]
                        for target in targets:
                            self.assertIn(target, MODULE_LAYERS, f"Unknown internal import '{target}' in {py_file.name}")
                            dst_layer = MODULE_LAYERS[target]
                            self.assertLess(
                                dst_layer,
                                src_layer,
                                f"Layer violation: {mod_name} (L{src_layer}) imports {target} (L{dst_layer})",
                            )

    def test_module_size_bounds_and_full_python39_type_annotations(self) -> None:
        for py_file in sorted(PKG_DIR.glob("*.py")):
            source = py_file.read_text(encoding="utf-8")
            line_count = len(source.splitlines())
            self.assertLessEqual(
                line_count,
                MAX_MODULE_LINES,
                f"{py_file.name} has {line_count} lines (exceeds {MAX_MODULE_LINES}-line limit)",
            )
            self.assertIn("from __future__ import annotations", source, f"{py_file.name} missing future annotations")

            tree = ast.parse(source, filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertIsNotNone(
                        node.returns,
                        f"Missing return type annotation on {py_file.name}:{node.lineno} def {node.name}()",
                    )
                    if node.returns is not None:
                        self.assertFalse(
                            _contains_pipe_union(node.returns),
                            f"Python 3.10+ '|' union in return annotation at {py_file.name}:{node.lineno}",
                        )
                    all_args = (
                        list(node.args.posonlyargs)
                        + list(node.args.args)
                        + list(node.args.kwonlyargs)
                    )
                    if node.args.vararg:
                        all_args.append(node.args.vararg)
                    if node.args.kwarg:
                        all_args.append(node.args.kwarg)
                    for idx, arg in enumerate(all_args):
                        if idx == 0 and arg.arg in ("self", "cls"):
                            continue
                        self.assertIsNotNone(
                            arg.annotation,
                            f"Missing type annotation for '{arg.arg}' on {py_file.name}:{node.lineno} def {node.name}()",
                        )
                        if arg.annotation is not None:
                            self.assertFalse(
                                _contains_pipe_union(arg.annotation),
                                f"Python 3.10+ '|' union on '{arg.arg}' at {py_file.name}:{node.lineno}",
                            )

    def test_tests_and_examples_avoid_python310_pipe_unions(self) -> None:
        check_files = list((ROOT / "tests").glob("*.py")) + list((ROOT / "examples").glob("*.py"))
        for py_file in sorted(check_files):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.returns is not None:
                        self.assertFalse(
                            _contains_pipe_union(node.returns),
                            f"Python 3.10+ '|' union in {py_file.name}:{node.lineno}",
                        )
                    for arg in list(node.args.args) + list(node.args.kwonlyargs):
                        if arg.annotation is not None:
                            self.assertFalse(
                                _contains_pipe_union(arg.annotation),
                                f"Python 3.10+ '|' union in {py_file.name}:{node.lineno}",
                            )

    def test_no_unused_or_misplaced_top_level_imports(self) -> None:
        for folder in ("src", "tests", "examples"):
            for py_file in sorted((ROOT / folder).rglob("*.py")):
                lines = py_file.read_text(encoding="utf-8").splitlines()
                tree = ast.parse("\n".join(lines), filename=str(py_file))
                seen_non_import = False
                imported: Dict[str, int] = {}
                for stmt in tree.body:
                    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                        continue
                    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                        if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
                            continue
                        noqa = "noqa" in lines[stmt.lineno - 1]
                        self.assertFalse(
                            seen_non_import and not noqa,
                            f"Misplaced module-level import (E402) in {py_file}:{stmt.lineno}",
                        )
                        if not noqa:
                            for alias in stmt.names:
                                bound = alias.asname or alias.name.split(".")[0]
                                imported[bound] = stmt.lineno
                    else:
                        seen_non_import = True

                used: Set[str] = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.Name):
                        used.add(node.id)
                    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                        for k in imported:
                            if k in node.value:
                                used.add(k)
                unused = {k: ln for k, ln in imported.items() if k not in used}
                self.assertEqual(unused, {}, f"Unused imports (F401) in {py_file}: {unused}")


if __name__ == "__main__":
    unittest.main()
