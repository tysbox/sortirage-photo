#!/bin/bash
# SORTRIAGE Launcher Script
# This script starts the SORTRIAGE server and opens the browser

# Set PATH to include common locations for exiftool and other tools
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"

# Get the absolute path of the project directory
APP_DIR="/Users/tysbox/Project/sortriage_app"

# Change to the project directory
cd "$APP_DIR"

# Python executable path
PY="$APP_DIR/.venv/bin/python"
if [ ! -x "$PY" ]; then
    PY="python3"
fi

# Port to use
PORT=8780

# Log file
LOG="$HOME/Library/Logs/sortriage.log"

# Check if server is already running
if curl -sf "http://127.0.0.1:8780/api/status" >/dev/null 2>&1; then
    # Server is already running, just open the browser
    open "http://127.0.0.1:8780/"
    exit 0
fi

# Server not running, start it
echo "Starting SORTRIAGE server..." >> "$LOG"

# Start the server in background
nohup "$PY" "$APP_DIR/run.py" --no-browser --port 8780 </dev/null >>"$LOG" 2>&1 &

# Wait for server to start (max 15 seconds, polling every 0.3 seconds)
for i in {1..50}; do
    sleep 0.3
    if curl -sf "http://127.0.0.1:8780/api/status" >/dev/null 2>&1; then
        # Server is ready, open browser
        open "http://127.0.0.1:8780/"
        exit 0
    fi
done

# Timeout - show error
osascript -e 'display alert "SORTRIAGE 起動失敗" message "~/Library/Logs/sortriage.log を確認してください"'
exit 1
