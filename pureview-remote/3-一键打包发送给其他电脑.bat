@echo off
chcp 65001 >nul
title PureView Remote - 3.一键打包发送给其他电脑
cd /d "%~dp0"
python pack_portable.py
echo.
if exist "dist\PureView-Remote-双端便携包.zip" (
    explorer /select,"%~dp0dist\PureView-Remote-双端便携包.zip"
)
pause
