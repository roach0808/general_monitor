#!/usr/bin/env bash
set -e

VENV=".venv"

if [ ! -d "$VENV" ]; then
  echo "Creating virtual environment…"
  python3 -m venv "$VENV"
fi

source "$VENV/bin/activate"

echo "Installing/updating dependencies…"
pip install -q -r requirements.txt

echo "Starting LinkedIn Monitor on http://localhost:5055"
python app.py
