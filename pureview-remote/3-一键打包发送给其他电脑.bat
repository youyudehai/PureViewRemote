@echo off
setlocal
cd /d "%~dp0"
title PureView Remote - Windows x64 build
if not exist ".venv\Scripts\python.exe" (
    where py >nul 2>&1
    if errorlevel 1 (
        python -m venv .venv
    ) else (
        py -3.12 -m venv .venv
    )
    if errorlevel 1 goto failed
)
set "PY=.venv\Scripts\python.exe"
"%PY%" -m pip install --only-binary=:all: -r requirements-build.txt
if errorlevel 1 goto failed
"%PY%" pack_portable.py
if errorlevel 1 goto failed
explorer /select,"%~dp0dist\PureViewRemote.exe"
exit /b 0
:failed
echo Build failed. Check Python 3.12 x64, Tcl/Tk, MSVC x64, Windows SDK and the error above.
pause
exit /b 1
