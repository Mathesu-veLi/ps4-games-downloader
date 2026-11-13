#!/usr/bin/env bash
# Para o bot do PS4 Games Downloader e quaisquer downloads em andamento.
# Seguro: só mata processos relacionados a este projeto (main.py, aria2c, curl,
# unrar, 7z) que estejam rodando dentro do diretório do projeto ou do diretório
# de download configurado no .env. Não toca em processos de outros programas
# do usuário (ex: bazarr, outros bots, etc.).
# Uso: ./stop_bot.sh

set -uo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="$PROJECT_DIR/bot.pid"

echo "🛑 Parando o bot do PS4 Games Downloader..."

# Diretório de download configurado no .env (para identificar downloads relacionados)
DOWNLOAD_DIR=""
if [[ -f "$PROJECT_DIR/.env" ]]; then
    DOWNLOAD_DIR="$(grep -E '^DOWNLOAD_DIR=' "$PROJECT_DIR/.env" | cut -d= -f2- | sed 's/^"//;s/"$//' || true)"
    if [[ "$DOWNLOAD_DIR" == \~* ]]; then
        DOWNLOAD_DIR="${HOME}/${DOWNLOAD_DIR#\~}"
    fi
    if [[ -z "$DOWNLOAD_DIR" ]]; then
        DOWNLOAD_DIR="$PROJECT_DIR"
    fi
else
    DOWNLOAD_DIR="$PROJECT_DIR"
fi

# Função: mata um processo com tentativas graciosas e forçadas
kill_process() {
    local pid="$1"
    local label="$2"
    if ! kill -0 "$pid" 2>/dev/null; then
        return 0
    fi
    echo "   Encerrando $label (PID $pid)..."
    kill "$pid" 2>/dev/null || true
    for i in $(seq 1 10); do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo "   ✅ $label (PID $pid) encerrado."
            return 0
        fi
        sleep 1
    done
    if kill -0 "$pid" 2>/dev/null; then
        echo "   ⚠️  Forçando encerramento de $label (PID $pid)..."
        kill -9 "$pid" 2>/dev/null || true
        sleep 1
        if kill -0 "$pid" 2>/dev/null; then
            echo "   ❌ Não foi possível encerrar $label (PID $pid)."
            return 1
        fi
        echo "   ✅ $label (PID $pid) encerrado à força."
    fi
    return 0
}

# 1. Mata o processo do bot pelo bot.pid, se existir
BOT_PID=""
if [[ -f "$PID_FILE" ]]; then
    BOT_PID="$(cat "$PID_FILE")"
    if kill -0 "$BOT_PID" 2>/dev/null; then
        CMD="$(ps -p "$BOT_PID" -o cmd= 2>/dev/null || true)"
        if echo "$CMD" | grep -q "main.py"; then
            kill_process "$BOT_PID" "processo do bot"
        else
            echo "   ⚠️  O PID $BOT_PID não é mais um processo main.py. Ignorando."
        fi
    else
        echo "   ⚠️  O PID $BOT_PID não está mais ativo."
    fi
    rm -f "$PID_FILE"
fi

# 2. Procura por processos main.py órfãos cujo cwd esteja dentro deste projeto
#    (isso pega o bot mesmo sem bot.pid)
while IFS= read -r pid; do
    [[ -z "$pid" ]] && continue
    CMD="$(ps -p "$pid" -o cmd= 2>/dev/null || true)"
    [[ -z "$CMD" ]] && continue
    # Só considera processos python que rodam main.py
    if ! echo "$CMD" | grep -q "main.py"; then
        continue
    fi
    CWDPID="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
    if [[ "$CWDPID" == "$PROJECT_DIR"/* || "$CWDPID" == "$PROJECT_DIR" ]]; then
        if [[ "$pid" != "$BOT_PID" ]]; then
            kill_process "$pid" "processo main.py órfão"
        fi
    fi
done < <(pgrep -f "python.*main.py" 2>/dev/null || true)

# 3. Para downloads em andamento (aria2c, aria2, unrar, 7z, curl) relacionados
#    ao projeto. Só mata se o cwd estiver dentro do projeto ou do diretório de
#    download configurado no .env.
echo "   Verificando downloads em andamento (aria2c, curl, unrar, 7z)..."
for tool in aria2c aria2 unrar 7z curl; do
    while IFS= read -r pid; do
        [[ -z "$pid" ]] && continue
        CWDPID="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
        CMD="$(ps -p "$pid" -o cmd= 2>/dev/null || true)"
        [[ -z "$CMD" ]] && continue
        if [[ "$CWDPID" == "$PROJECT_DIR"/* || "$CWDPID" == "$DOWNLOAD_DIR"/* || "$CWDPID" == "$PROJECT_DIR" || "$CWDPID" == "$DOWNLOAD_DIR" ]]; then
            kill_process "$pid" "download $tool"
        fi
    done < <(pgrep -f "$tool" 2>/dev/null || true)
done

echo "✅ Bot e downloads relacionados ao projeto foram parados."
