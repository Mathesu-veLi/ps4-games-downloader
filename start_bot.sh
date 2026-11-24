#!/usr/bin/env bash
# Starts the PS4 Games Downloader bot in the background.
# Usage: ./start_bot.sh

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$PROJECT_DIR/.venv"
LOG_FILE="$PROJECT_DIR/bot.log"
PID_FILE="$PROJECT_DIR/bot.pid"

# Checks if it is already running
if [[ -f "$PID_FILE" ]]; then
    OLD_PID="$(cat "$PID_FILE")"
    if kill -0 "$OLD_PID" 2>/dev/null && ps -p "$OLD_PID" -o cmd= | grep -q "main.py"; then
        echo "⚠️  The bot is already running with PID $OLD_PID."
        echo "   To stop, use: ./stop_bot.sh"
        exit 0
    fi
fi

# Checks if the virtual environment exists
if [[ ! -x "$VENV/bin/python" ]]; then
    echo "❌ Virtual environment not found in $VENV"
    echo "   Create with: python3 -m venv .venv && source .venv/bin/activate && pip install -e ."
    exit 1
fi

# Checks if .env exists
if [[ ! -f "$PROJECT_DIR/.env" ]]; then
    echo "❌ .env file not found."
    echo "   Copy and configure: cp .env.example .env"
    exit 1
fi

echo "🚀 Starting the PS4 Games Downloader bot..."
cd "$PROJECT_DIR"
source "$VENV/bin/activate"

# Starts in the background with nohup
nohup python main.py --bot > "$LOG_FILE" 2>&1 &
BOT_PID=$!
echo "$BOT_PID" > "$PID_FILE"

# Waits a bit to confirm it started
sleep 3
if kill -0 "$BOT_PID" 2>/dev/null; then
    echo "✅ Bot started with PID $BOT_PID"
    echo "   Log: $LOG_FILE"
    echo "   To stop: ./stop_bot.sh"
else
    echo "❌ Failed to start the bot. Check the log:"
    echo "   tail -50 $LOG_FILE"
    rm -f "$PID_FILE"
    exit 1
fi
