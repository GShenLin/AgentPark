# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the standalone cross-platform AgentPark ACP binary."""
from pathlib import Path
import sys
from PyInstaller.utils.hooks import collect_all, collect_submodules


def _collect_tree(folder: str) -> list[tuple[str, str]]:
    root = Path(folder)
    if not root.is_dir():
        return []
    entries: list[tuple[str, str]] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
            continue
        relative_parent = path.parent.as_posix()
        entries.append((path.as_posix(), relative_parent))
    return entries


hiddenimports = []
hiddenimports += collect_submodules("src")
hiddenimports += collect_submodules("nodes")
hiddenimports += collect_submodules("functions")

datas = _collect_tree("functions") + _collect_tree("nodes")
binaries = []

if sys.platform == "win32":
    hiddenimports += ["cv2", "windows_capture.windows_capture"]
    pkg_datas, pkg_binaries, pkg_imports = collect_all("comtypes")
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_imports

for package in ("lancedb", "pyarrow", "pypdfium2"):
    pkg_datas, pkg_binaries, pkg_imports = collect_all(package)
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_imports

_jieba_excluded = ("lac_small", "posseg", "analyse")
jieba_datas, jieba_binaries, jieba_imports = collect_all("jieba")
datas += [
    entry
    for entry in jieba_datas
    if not any(part in entry[1].replace("\\", "/").split("/") for part in _jieba_excluded)
]
binaries += jieba_binaries
hiddenimports += [
    mod
    for mod in jieba_imports
    if not any(mod == f"jieba.{part}" or mod.startswith(f"jieba.{part}.") for part in _jieba_excluded)
]

a = Analysis(
    ["scripts/agentpark_acp.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "flask",
        "pywinauto",
        "win32ui",
        "claude_agent_sdk",
        "jieba.lac_small",
        "jieba.posseg",
        "jieba.analyse",
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    contents_directory="_internal",
    name="agentpark-acp",
    icon="desktop/node-window/assets/agentpark.ico" if sys.platform == "win32" else None,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="agentpark-acp",
)
