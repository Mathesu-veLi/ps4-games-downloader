#!/usr/bin/env bash
# Stops the PS4 Games Downloader bot and any ongoing downloads.
# Safe: only kills processes related to this project (main.py, aria2c, curl,
# unrar, 7z) that are running within the project directory or the download
# directory configured in .env. Does not touch other user programs
# (e.g.: bazarr, other bots, etc.).
# Usage: ./stop_bot.sh

set -uo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="$PROJECT_DIR/bot.pid"

echo "🛑 Stopping the PS4 Games Downloader bot..."

# Download directory configured in config.py (to identify related downloads)
PYTHON_BIN="$PROJECT_DIR/.venv/bin/python"
[[ -x "$PYTHON_BIN" ]] || PYTHON_BIN="$(command -v python3 || true)"
DOWNLOAD_DIR=""
if [[ -n "$PYTHON_BIN" ]]; then
    DOWNLOAD_DIR="$(cd "$PROJECT_DIR" && "$PYTHON_BIN" -c 'import config; print(config.DOWNLOAD_DIR)' 2>/dev/null || true)"
fi
if [[ -z "$DOWNLOAD_DIR" ]]; then
    DOWNLOAD_DIR="$PROJECT_DIR"
fi

# Function: kills a process with graceful and forced attempts
kill_process() {
    local pid="$1"
    local label="$2"
    if ! kill -0 "$pid" 2>/dev/null; then
        return 0
    fi
    echo "   Stopping $label (PID $pid)..."
    kill "$pid" 2>/dev/null || true
    for i in $(seq 1 10); do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo "   ✅ $label (PID $pid) stopped."
            return 0
        fi
        sleep 1
    done
    if kill -0 "$pid" 2>/dev/null; then
        echo "   ⚠️  Forcing stop of $label (PID $pid)..."
        kill -9 "$pid" 2>/dev/null || true
        sleep 1
        if kill -0 "$pid" 2>/dev/null; then
            echo "   ❌ Could not stop $label (PID $pid)."
            return 1
        fi
        echo "   ✅ $label (PID $pid) forcefully stopped."
    fi
    return 0
}

# 1. Kills the bot process from bot.pid, if it exists
BOT_PID=""
if [[ -f "$PID_FILE" ]]; then
    BOT_PID="$(cat "$PID_FILE")"
    if kill -0 "$BOT_PID" 2>/dev/null; then
        CMD="$(ps -p "$BOT_PID" -o cmd= 2>/dev/null || true)"
        if echo "$CMD" | grep -q "main.py"; then
            kill_process "$BOT_PID" "bot process"
        else
            echo "   ⚠️  PID $BOT_PID is no longer a main.py process. Ignoring."
        fi
    else
        echo "   ⚠️  PID $BOT_PID is no longer active."
    fi
    rm -f "$PID_FILE"
fi

# 2. Looks for orphan main.py processes whose cwd is within this project
#    (this catches the bot even without bot.pid)
while IFS= read -r pid; do
    [[ -z "$pid" ]] && continue
    CMD="$(ps -p "$pid" -o cmd= 2>/dev/null || true)"
    [[ -z "$CMD" ]] && continue
    # Only considers python processes running main.py
    if ! echo "$CMD" | grep -q "main.py"; then
        continue
    fi
    CWDPID="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
    if [[ "$CWDPID" == "$PROJECT_DIR"/* || "$CWDPID" == "$PROJECT_DIR" ]]; then
        if [[ "$pid" != "$BOT_PID" ]]; then
            kill_process "$pid" "orphan main.py process"
        fi
    fi
done < <(pgrep -f "python.*main.py" 2>/dev/null || true)

# 3. Stops ongoing downloads (aria2c, aria2, unrar, 7z, curl) related
#    to the project. Only kills if cwd is within the project or the download
#    directory configured in .env.
echo "   Checking ongoing downloads (aria2c, curl, unrar, 7z)..."
for tool in aria2c aria2 unrar 7z curl; do
    while IFS= read -r pid; do
        [[ -z "$pid" ]] && continue
        CWDPID="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
        CMD="$(ps -p "$pid" -o cmd= 2>/dev/null || true)"
        [[ -z "$CMD" ]] && continue
        if [[ "$CWDPID" == "$PROJECT_DIR"/* || "$CWDPID" == "$DOWNLOAD_DIR"/* || "$CWDPID" == "$PROJECT_DIR" || "$CWDPID" == "$DOWNLOAD_DIR" ]]; then
            kill_process "$pid" "$tool download"
        fi
    done < <(pgrep -f "$tool" 2>/dev/null || true)
done

echo "✅ Bot and project-related downloads have been stopped."
