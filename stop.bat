@echo off
title Stop Cloud Music Server
cd /d "%~dp0"
if not exist "data\server.pid" (
    echo Server PID file not found. Server may already be stopped.
    pause
    exit /b 1
)
set /p SERVER_PID=<"data\server.pid"
taskkill /PID %SERVER_PID% /F >nul 2>&1
if errorlevel 1 (
    echo Failed to stop PID %SERVER_PID%. Server may already be stopped.
) else (
    del /q "data\server.pid" >nul 2>&1
    echo Cloud Music Server stopped.
)
pause
