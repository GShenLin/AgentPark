# -*- mode: python ; coding: utf-8 -*-
a = Analysis(['AgentParkUpdater.py'], pathex=[], binaries=[], datas=[],
             hiddenimports=[], hookspath=[], runtime_hooks=[], excludes=[])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name='AgentParkUpdater',
          icon='desktop/node-window/assets/agentpark.ico', console=True, upx=False)
