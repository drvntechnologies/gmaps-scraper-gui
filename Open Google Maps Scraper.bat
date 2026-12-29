@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo First run: running setup.bat...
  call setup.bat
  if errorlevel 1 exit /b 1
)

.venv\Scripts\python.exe gui_app.py %*
if errorlevel 1 (
  echo Google Maps Scraper exited with an error.
  pause
)
