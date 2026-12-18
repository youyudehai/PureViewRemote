@echo off
chcp 65001 >nul
title PureView Remote - 下载/更新 EasyTier 核心组件
cd /d "%~dp0"
python easytier_mgr.py --download
echo.
pause
