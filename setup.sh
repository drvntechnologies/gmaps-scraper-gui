#!/usr/bin/env bash
# One-time setup on macOS (or Linux). Creates .venv, installs packages and Chromium.
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 not found. Install it from https://www.python.org/downloads/ or with: brew install python"
  exit 1
fi

echo "Using $(python3 --version)"
if [ ! -d .venv ]; then
  echo "Creating virtual environment (.venv)..."
  python3 -m venv .venv
fi
source .venv/bin/activate
python -m pip install --upgrade pip >/dev/null
echo "Installing Python packages..."
python -m pip install -r requirements.txt
echo "Installing Playwright Chromium browser..."
python -m playwright install chromium
# The app window uses pywebview (macOS built-in WebKit). If it can't be installed,
# the app still works in a Chrome/Edge app window or your browser.
if [ "$(uname)" = "Darwin" ]; then
  python -m pip install "pywebview>=5.0" || echo "Note: pywebview not installed; the app will open in a browser window instead."
fi
mkdir -p output logs
chmod +x run.sh gui.sh "Open Google Maps Scraper.command" 2>/dev/null || true
chmod +x "Google Maps Scraper.app/Contents/MacOS/GmapsScraper" 2>/dev/null || true
echo
echo "Setup done."
echo "  App:          double-click \"Google Maps Scraper.app\" (or run ./gui.sh)"
echo "  Command line: edit queries.txt / config.yaml, then run ./run.sh"
