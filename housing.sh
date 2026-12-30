Bash
#!/bin/bash
set -e

# Move to the Jenkins workspace directory where housing.sh and houseSearch.py live
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# Create a local virtual environment inside the workspace if missing
if [ ! -d ".venv" ]; then
  python3 -m venv .venv
fi

# Install dependencies into .venv
.venv/bin/python -m pip install --upgrade pip -q
if [ -f "requirements.txt" ]; then
  .venv/bin/pip install -r requirements.txt -q
else
  .venv/bin/pip install homeharvest pandas requests pymysql -q
fi

echo "Running $SCRIPT_DIR/houseSearch.py..."
.venv/bin/python houseSearch.py
