@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul

set "PY=python"
where python >nul 2>nul
if errorlevel 1 (
  where py >nul 2>nul
  if errorlevel 1 (
    echo Python 3.10 or newer is required.
    echo Download it from https://www.python.org/downloads/windows/ and enable "Add python.exe to PATH".
    pause
    exit /b 1
  )
  set "PY=py"
)

%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)"
if errorlevel 1 (
  echo Python 3.10 or newer is required.
  pause
  exit /b 1
)

%PY% run.py
if errorlevel 1 pause
endlocal
