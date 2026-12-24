@echo off
chcp 65001 >nul
title Cloud Music Server
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8

if defined PYTHON_EXE goto run
set PYTHON_EXE=python
python --version >nul 2>&1
if errorlevel 1 (
    where py >nul 2>&1
    if not errorlevel 1 (
        set PYTHON_EXE=py
    ) else (
        echo [ERROR] Python 3.10+ not found in PATH.
        echo Please install Python from https://www.python.org/ or set PYTHON_EXE environment variable.
        pause
        exit /b 1
    )
)

:run
"%PYTHON_EXE%" run.py %*
if errorlevel 1 pause
