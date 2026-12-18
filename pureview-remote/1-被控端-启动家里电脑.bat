@echo off
chcp 65001 >nul
title PureView Remote - 1.被控端（家里电脑）
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" set "PATH=%CD%\.venv\Scripts;%PATH%"

if not exist "bin\easytier\easytier-core.exe" (
    echo 首次运行未检测到 EasyTier 核心，正在从官方自动下载...
    python easytier_mgr.py --download
)

echo.
echo 正在启动 PureView Remote 被控端（RTX 原画硬件编码 + EasyTier 免管理员 P2P 组网）...
python start.py %*
echo.
pause
