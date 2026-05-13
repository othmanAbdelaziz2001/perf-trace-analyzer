#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

# Create venv if missing
if [ ! -d ".venv" ]; then
  echo "→ Creating virtual environment…"
  python3 -m venv .venv
fi

source .venv/bin/activate

# Install deps if needed
pip install -q -r requirements.txt

echo ""
echo "  ⚡ PerfTrace Analyzer"
echo "  ─────────────────────────────────────"
echo "  Open → http://localhost:8765"
echo "  Stop → Ctrl+C"
echo ""

# Open browser after short delay
(sleep 1.5 && open http://localhost:8765) &

uvicorn backend.main:app --host 0.0.0.0 --port 8765 --reload
