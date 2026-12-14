"""Enforce layered package boundaries and source hygiene across src/."""
from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = ROOT / "src"
UTF8_BOM = b"\xef\xbb\xbf"


def _subpackage_edges() -> tuple[dict[str, set[str]], list[str]]:
    edges: dict[str, set[str]] = defaultdict(set)
    reverse_web_backend: list[str] = []
    subpackages = {p.name for p in SRC_ROOT.iterdir() if p.is_dir() and (p / "__init__.py").exists()}

    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT)
        if len(rel.parts) < 2:
            continue
        src_pkg = rel.parts[0]
        if src_pkg not in subpackages:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                targets.append(node.module)
            elif isinstance(node, ast.Import):
                targets.extend(alias.name for alias in node.names)
            for mod in targets:
                if not mod.startswith("src."):
                    continue
                parts = mod.split(".")
                if len(parts) < 2:
                    continue
                dst_pkg = parts[1]
                if dst_pkg in subpackages and dst_pkg != src_pkg:
                    edges[src_pkg].add(dst_pkg)
                if src_pkg != "web_backend" and dst_pkg == "web_backend":
                    reverse_web_backend.append(f"{path.relative_to(ROOT)}:{node.lineno}: {mod}")
    return edges, reverse_web_backend


def test_no_bidirectional_src_subpackage_cycles() -> None:
    edges, _ = _subpackage_edges()
    cycles = sorted(
        {tuple(sorted((a, b))) for a, bs in edges.items() for b in bs if a in edges.get(b, set())}
    )
    assert not cycles, f"Bidirectional subpackage cycles detected: {cycles}"


def test_no_reverse_imports_into_web_backend() -> None:
    _, reverse_web_backend = _subpackage_edges()
    assert not reverse_web_backend, "Other src subpackages must not import src.web_backend:\n" + "\n".join(
        reverse_web_backend
    )


def test_python_sources_have_no_utf8_bom() -> None:
    bom_files: list[str] = []
    for folder in ("src", "functions", "nodes"):
        base = ROOT / folder
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            if path.read_bytes().startswith(UTF8_BOM):
                bom_files.append(str(path.relative_to(ROOT)))
    assert not bom_files, "Strip UTF-8 BOM from source files:\n" + "\n".join(bom_files)
