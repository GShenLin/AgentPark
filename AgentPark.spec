# -*- mode: python ; coding: utf-8 -*-
import sys
from PyInstaller.utils.hooks import collect_all, collect_submodules

hiddenimports = []
hiddenimports += collect_submodules('src')
hiddenimports += collect_submodules('nodes')
hiddenimports += collect_submodules('functions')
hiddenimports += collect_submodules('fastapi')
hiddenimports += collect_submodules('uvicorn')
hiddenimports += ['src.native._agentpark_native']
computer_datas, computer_binaries = [], []
if sys.platform == 'win32':
    hiddenimports += ['cv2', 'windows_capture.windows_capture']
    package_datas, package_binaries, package_imports = collect_all('comtypes')
    computer_datas += package_datas
    computer_binaries += package_binaries
    hiddenimports += package_imports

# Knowledge PDF parsing uses PDFium native DLLs at runtime.
# Vector search and Chinese tokenization run in src.native._agentpark_native (Rust).
for package in ('pypdfium2',):
    package_datas, package_binaries, package_imports = collect_all(package)
    computer_datas += package_datas
    computer_binaries += package_binaries
    hiddenimports += package_imports


a = Analysis(
    ['scripts\\packaged_server.py'],
    pathex=[],
    binaries=computer_binaries,
    datas=[('webui\\dist', 'webui\\dist'), ('scripts\\portable\\Restart.bat', '.')] + computer_datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['flask', 'pywinauto', 'win32ui', 'claude_agent_sdk', 'lancedb', 'pyarrow', 'jieba'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    contents_directory='deploy',
    name='AgentPark',
    icon='desktop/node-window/assets/agentpark.ico' if sys.platform == 'win32' else None,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=sys.platform != 'win32',
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

distribution = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name='AgentPark')
