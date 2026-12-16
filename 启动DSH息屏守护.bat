@echo off
chcp 65001 >nul
rem DSH keep-awake guard launcher (portable)
set "GUARD_DIR=%~dp0"
set "PYW=pythonw"
if exist "%GUARD_DIR%.venv\Scripts\pythonw.exe" set "PYW=%GUARD_DIR%.venv\Scripts\pythonw.exe"
if /i "%PYW%"=="pythonw" (
  where pythonw >nul 2>nul
  if errorlevel 1 (
    echo pythonw.exe not found. Install Python 3.10+ and add it to PATH, or create a .venv in this folder.
    pause
    exit /b 1
  )
)
start "" "%PYW%" "%GUARD_DIR%dsh_keep_awake.py"
