@echo off
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
  echo Python 3 was not found in PATH. Install Python 3.10+ from https://www.python.org/downloads/ and check "Add Python to PATH".
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment ^(.venv^)...
  python -m venv .venv
  if errorlevel 1 (
    echo Failed to create virtual environment.
    pause
    exit /b 1
  )
)

echo Installing Python packages...
.venv\Scripts\python.exe -m pip install --upgrade pip >nul
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 (
  echo Package installation failed.
  pause
  exit /b 1
)

echo Installing Playwright Chromium browser...
.venv\Scripts\python.exe -m playwright install chromium
if errorlevel 1 (
  echo Chromium download failed.
  pause
  exit /b 1
)

.venv\Scripts\python.exe -m pip install "pywebview>=5.0" >nul 2>nul
if not exist output mkdir output
if not exist logs mkdir logs

echo.
echo Setup done. Double-click "Open Google Maps Scraper.bat" to launch the GUI.
pause
