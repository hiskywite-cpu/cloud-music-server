@echo off
chcp 65001 >nul
title Open Firewall Port 4533
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo Requesting administrator privilege...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)
netsh advfirewall firewall delete rule name="CloudMusic-Subsonic-4533" >nul 2>&1
netsh advfirewall firewall add rule name="CloudMusic-Subsonic-4533" dir=in action=allow protocol=TCP localport=4533 profile=private,domain
if %errorlevel% equ 0 (
    echo.
    echo [OK] Port 4533 is now open for phones on your local network!
) else (
    echo [FAIL] Failed to add firewall rule.
)
echo.
pause
