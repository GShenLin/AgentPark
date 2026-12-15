# -*- mode: python ; coding: utf-8 -*-
import sys
from PyInstaller.utils.hooks import collect_all, collect_submodules

hiddenimports = []
hiddenimports += collect_submodules('src')
hiddenimports += collect_submodules('nodes')
hiddenimports += collect_submodules('functions')
hiddenimports += collect_submodules('fastapi')
hiddenimports += collect_submodules('uvicorn')
computer_datas, computer_binaries = [], []
if sys.platform == 'win32':
    hiddenimports += ['cv2', 'windows_capture.windows_capture']
    package_datas, package_binaries, package_imports = collect_all('comtypes')
    computer_datas += package_datas
    computer_binaries += package_binaries
    hiddenimports += package_imports

# Knowledge indexing uses LanceDB/Arrow, PDFium and the Chinese tokenizer at
# runtime. These packages contain dynamically loaded native/data files which
# ordinary import analysis does not reliably discover in a frozen executable.
for package in ('lancedb', 'pyarrow', 'pypdfium2'):
    package_datas, package_binaries, package_imports = collect_all(package)
    computer_datas += package_datas
    computer_binaries += package_binaries
    hiddenimports += package_imports

# Only collect jieba's core tokenizer & dict.txt (HMM=False never uses lac_small/posseg/analyse).
_jieba_excluded = ('lac_small', 'posseg', 'analyse')
jieba_datas, jieba_binaries, jieba_imports = collect_all('jieba')
computer_datas += [
    entry for entry in jieba_datas
    if not any(part in entry[1].replace('\\', '/').split('/') for part in _jieba_excluded)
]
computer_binaries += jieba_binaries
hiddenimports += [
    mod for mod in jieba_imports
    if not any(mod == f'jieba.{part}' or mod.startswith(f'jieba.{part}.') for part in _jieba_excluded)
]


a = Analysis(
    ['scripts\\packaged_server.py'],
    pathex=[],
    binaries=computer_binaries,
    datas=[('webui\\dist', 'webui\\dist'), ('scripts\\portable\\Restart.bat', '.')] + computer_datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['flask', 'pywinauto', 'win32ui', 'claude_agent_sdk', 'jieba.lac_small', 'jieba.posseg', 'jieba.analyse'],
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
