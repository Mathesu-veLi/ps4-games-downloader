#!/usr/bin/env bash
# Inicia o bot do PS4 Games Downloader em segundo plano.
# Uso: ./start_bot.sh

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$PROJECT_DIR/.venv"
LOG_FILE="$PROJECT_DIR/bot.log"
PID_FILE="$PROJECT_DIR/bot.pid"

# Verifica se já está rodando
if [[ -f "$PID_FILE" ]]; then
    OLD_PID="$(cat "$PID_FILE")"
    if kill -0 "$OLD_PID" 2>/dev/null && ps -p "$OLD_PID" -o cmd= | grep -q "main.py"; then
        echo "⚠️  O bot já está rodando com PID $OLD_PID."
        echo "   Para parar, use: ./stop_bot.sh"
        exit 0
    fi
fi

# Verifica se o ambiente virtual existe
if [[ ! -x "$VENV/bin/python" ]]; then
    echo "❌ Ambiente virtual não encontrado em $VENV"
    echo "   Crie com: python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt"
    exit 1
fi

# Verifica se o .env existe
if [[ ! -f "$PROJECT_DIR/.env" ]]; then
    echo "❌ Arquivo .env não encontrado."
    echo "   Copie e configure: cp .env.example .env"
    exit 1
fi

echo "🚀 Iniciando o bot do PS4 Games Downloader..."
cd "$PROJECT_DIR"
source "$VENV/bin/activate"

# Inicia em segundo plano com nohup
nohup python main.py --bot > "$LOG_FILE" 2>&1 &
BOT_PID=$!
echo "$BOT_PID" > "$PID_FILE"

# Aguarda um pouco para confirmar que iniciou
sleep 3
if kill -0 "$BOT_PID" 2>/dev/null; then
    echo "✅ Bot iniciado com PID $BOT_PID"
    echo "   Log: $LOG_FILE"
    echo "   Para parar: ./stop_bot.sh"
else
    echo "❌ Falha ao iniciar o bot. Verifique o log:"
    echo "   tail -50 $LOG_FILE"
    rm -f "$PID_FILE"
    exit 1
fi
