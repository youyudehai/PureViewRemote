@echo off
chcp 65001 >nul
title PureView Remote - 2.控制端（连接家里电脑）
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0client_connect.ps1" %*
echo.
pause
