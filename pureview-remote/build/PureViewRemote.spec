# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_submodules
from PyInstaller.utils.hooks import collect_all

datas = [('C:/Users/HZSY/.gemini/antigravity/scratch/pureview-remote/web', 'web'), ('C:/Users/HZSY/.gemini/antigravity/scratch/pureview-remote/bin/easytier/version.txt', 'bin/easytier')]
binaries = [('C:/Users/HZSY/.gemini/antigravity/scratch/pureview-remote/bin/easytier/easytier-core.exe', 'bin/easytier'), ('C:/Users/HZSY/.gemini/antigravity/scratch/pureview-remote/bin/easytier/easytier-cli.exe', 'bin/easytier'), ('C:/Users/HZSY/.gemini/antigravity/scratch/pureview-remote/bin/easytier/wintun.dll', 'bin/easytier'), ('C:/Users/HZSY/.gemini/antigravity/scratch/pureview-remote/build/stage/ffmpeg/ffmpeg.exe', 'bin/ffmpeg'), ('C:/Users/HZSY/AppData/Local/Programs/Python/Python315/Lib/site-packages/sdl2dll/dll/SDL2.dll', 'bin/sdl2'), ('C:/Users/HZSY/.gemini/antigravity/scratch/pureview-remote/bin/easytier/Packet.dll', 'bin/easytier')]
hiddenimports = ['native_viewer', 'PIL._tkinter_finder']
hiddenimports += collect_submodules('sdl2')
hiddenimports += collect_submodules('websockets')
tmp_ret = collect_all('av')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['C:/Users/HZSY/.gemini/antigravity/scratch/pureview-remote/gui_app.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['cryptography', 'imageio_ffmpeg', 'sdl2dll', 'google', 'pydantic', 'pydantic_core', 'httpx2', 'httpcore2', 'anyio', 'pytest'],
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
    name='PureViewRemote',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['C:/Users/HZSY/.gemini/antigravity/scratch/pureview-remote/web/icon.ico'],
)
