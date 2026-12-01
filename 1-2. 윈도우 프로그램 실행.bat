@echo off
chcp 65001 >nul
title 미용실 멀티업로더
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

set "PYTHONW_EXE="
for %%C in (
    "%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
    "%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe"
    "%LOCALAPPDATA%\Programs\Python\Python314\pythonw.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe"
    "%LOCALAPPDATA%\Programs\Python\Python310\pythonw.exe"
    "%ProgramFiles%\Python312\pythonw.exe"
    "%ProgramFiles%\Python313\pythonw.exe"
    "%ProgramFiles%\Python314\pythonw.exe"
    "%ProgramFiles%\Python311\pythonw.exe"
    "%ProgramFiles%\Python310\pythonw.exe"
) do (
    if not defined PYTHONW_EXE if exist "%%~C" set "PYTHONW_EXE=%%~C"
)

if not defined PYTHONW_EXE (
    for /f "delims=" %%P in ('where pythonw.exe 2^>nul') do (
        echo "%%P" | findstr /i "WindowsApps" >nul
        if errorlevel 1 if not defined PYTHONW_EXE set "PYTHONW_EXE=%%P"
    )
)

if not defined PYTHONW_EXE (
    for %%C in (
        "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
    ) do (
        if not defined PYTHONW_EXE if exist "%%~C" set "PYTHONW_EXE=%%~C"
    )
)

if not defined PYTHONW_EXE (
    for /f "delims=" %%P in ('where python.exe 2^>nul') do (
        echo "%%P" | findstr /i "WindowsApps" >nul
        if errorlevel 1 if not defined PYTHONW_EXE set "PYTHONW_EXE=%%P"
    )
)

if not defined PYTHONW_EXE (
    echo [오류] Python을 찾을 수 없습니다. [1-1. 윈도우 최초설치.bat]을 먼저 실행해 주세요.
    pause
    exit /b 1
)

start "" "%PYTHONW_EXE%" "%~dp0launcher.py"
exit
