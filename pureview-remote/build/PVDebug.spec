# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_submodules

hiddenimports = ['PIL._tkinter_finder']
hiddenimports += collect_submodules('websockets')


a = Analysis(
    ['C:/Users/HZSY/.gemini/antigravity/scratch/pureview-remote/gui_app.py'],
    pathex=[],
    binaries=[('C:/Users/HZSY/.gemini/antigravity/scratch/pureview-remote/bin/easytier/easytier-core.exe', 'bin/easytier'), ('C:/Users/HZSY/.gemini/antigravity/scratch/pureview-remote/bin/easytier/easytier-cli.exe', 'bin/easytier'), ('C:/Users/HZSY/.gemini/antigravity/scratch/pureview-remote/bin/easytier/wintun.dll', 'bin/easytier'), ('C:/Users/HZSY/.gemini/antigravity/scratch/pureview-remote/build/stage/ffmpeg/ffmpeg.exe', 'bin/ffmpeg')],
    datas=[('C:/Users/HZSY/.gemini/antigravity/scratch/pureview-remote/web', 'web')],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['imageio_ffmpeg'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='PVDebug',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
