@echo off
chcp 65001 >nul
title PureView Remote - 防火墙端口放行
echo 正在请求管理员权限以放行 Windows 防火墙端口 (TCP 8443 与 EasyTier P2P 11010)...
net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -NoProfile -Command "Start-Process '%~f0' -Verb RunAs"
    exit /b
)
netsh advfirewall firewall delete rule name="PureView Remote (TCP 8443)" >nul 2>&1
netsh advfirewall firewall add rule name="PureView Remote (TCP 8443)" dir=in action=allow protocol=TCP localport=8443 profile=any
netsh advfirewall firewall delete rule name="PureView Remote Native (UDP 8444)" >nul 2>&1
netsh advfirewall firewall add rule name="PureView Remote Native (UDP 8444)" dir=in action=allow protocol=UDP localport=8444 profile=any
netsh advfirewall firewall delete rule name="PureView EasyTier P2P (UDP 11010)" >nul 2>&1
netsh advfirewall firewall add rule name="PureView EasyTier P2P (UDP 11010)" dir=in action=allow protocol=UDP localport=11010 profile=any
netsh advfirewall firewall delete rule name="PureView EasyTier P2P (TCP 11010)" >nul 2>&1
netsh advfirewall firewall add rule name="PureView EasyTier P2P (TCP 11010)" dir=in action=allow protocol=TCP localport=11010 profile=any
echo.
echo [完成] 已放行 TCP 8443（原画远控）和 TCP/UDP 11010（EasyTier P2P 打洞），局域网与外网均可畅通直连！
pause
