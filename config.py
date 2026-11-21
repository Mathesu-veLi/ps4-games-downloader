"""Configuração do PS4 Games Downloader.

Edite os valores abaixo para o seu console e preferências.
Segredos (tokens e chaves de API) e dados específicos da sua máquina (IP do
PS4, diretórios) ficam no arquivo .env — veja .env.example.
"""
import os
import socket
from enum import Enum
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent


def _env_path(name: str, default: "Path | None" = None) -> "Path | None":
    """Lê um caminho do .env (aceita ~); devolve `default` se estiver vazio."""
    raw = os.getenv(name, "").strip().strip('"').strip("'")
    return Path(raw).expanduser() if raw else default


# ===========================================================================
# SEGREDOS — lidos do .env (NÃO coloque valores aqui)
# ===========================================================================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")

# ===========================================================================
# TELEGRAM
# ===========================================================================
# IDs do Telegram autorizados (lista vazia = permite qualquer um).
# Lido do .env: TELEGRAM_ALLOWED_USERS=123,456
_allowed_users_raw = os.getenv("TELEGRAM_ALLOWED_USERS", "")
TELEGRAM_ALLOWED_USERS = [
    int(u.strip()) for u in _allowed_users_raw.split(",") if u.strip().isdigit()
]

# ===========================================================================
# LLM — provedor de IA
# ===========================================================================
LLM_PROVIDER = "kilo"
LLM_MODEL = "particle-ai/particle-1:free"
LLM_BASE_URL = "https://ai-gateway.kilo.ai/api/v1"
LLM_FALLBACK_MODELS = [
    "reflection/beam-free",
    "kilo-auto/free",
    "inclusionai/ling-3.2-flash:free",
]

# ===========================================================================
# PS4 — console e rede local
# ===========================================================================
class PS4Model(str, Enum):
    SLIM = "PS4 Slim"
    FAT = "PS4 Fat"
    PRO = "PS4 Pro"


PS4_MODEL = PS4Model.SLIM
PS4_PORT = 9090
PS4_FIRMWARE = "9.00"
PS4_HEN_VERSION = "GoldHEN v2.4b18.3"

# IP do console na rede local (obrigatório) — definido no .env
PS4_IP = os.getenv("PS4_IP", "").strip()


def _detect_pc_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return ""


# IP do PC que roda o bot: fixe com PC_IP no .env ou deixe vazio para detectar
PC_IP = os.getenv("PC_IP", "").strip() or _detect_pc_ip()

# Porta do DirectPackageInstaller
DPI_PORT = 8080

# ===========================================================================
# PREFERÊNCIAS DE VERSÃO — idioma e região usados pela LLM na escolha
# ===========================================================================
class Region(str, Enum):
    USA = "USA"
    EUR = "EUR"
    JPN = "JPN"
    ASIA = "ASIA"


# Idioma desejado para áudio/voz e legendas, em texto livre (vai direto para o
# prompt da LLM). Ex.: "Português (PT-BR)", "Inglês", "Espanhol", "Japonês".
PREFERRED_LANGUAGE = "Português (PT-BR)"

# Regiões em ordem de preferência: a primeira é a preferida e as seguintes
# servem de desempate. Ex.: [Region.JPN, Region.ASIA, Region.USA, Region.EUR]
PREFERRED_REGIONS = [Region.USA, Region.EUR, Region.JPN, Region.ASIA]

# ===========================================================================
# ARMAZENAMENTO
# ===========================================================================
# Espaço livre mínimo (GB) em DOWNLOAD_DIR para aceitar um novo pedido. Um jogo
# grande pode passar de 40 GB e a extração do .rar precisa de espaço extra.
MIN_FREE_SPACE_GB = 60

# Caminhos da sua máquina — definidos no .env
DOWNLOAD_DIR = _env_path("DOWNLOAD_DIR", BASE_DIR / "downloads")
DIRECT_PACKAGE_INSTALLER_PATH = _env_path("DIRECT_PACKAGE_INSTALLER_PATH")

# Calcula e registra o SHA-256 de cada .pkg antes de enviá-lo ao PS4 (útil para
# conferir com o hash da página, se houver). Ler pacotes de dezenas de GB leva
# alguns minutos, então fica desligado por padrão.
VERIFY_PKG_HASH = False

# ===========================================================================
# DOWNLOADS (aria2c / 1fichier-dl)
# ===========================================================================
ARIA2C_MAX_CONNECTIONS = 8
ARIA2C_SPLIT = 8

FICHIER_DL_CLI_DIR = _env_path("FICHIER_DL_CLI_DIR", Path.home() / "Projects" / "1fichier-dl-cli")

# ===========================================================================
# KITSUNE / FALLBACK
# ===========================================================================
# Define se o fluxo de resolução usa o Kitsune (navegador Zen/Firefox aberto
# com a extensão Kitsune) ou o método sem navegador (httpx + patchright para
# Akirabox / fastforward para agregadores). Quando verdadeiro, o Kitsune é
# tentado primeiro e, em caso de erro, cai no método sem navegador.
USE_KITSUNE = True

# ===========================================================================
# LOGS
# ===========================================================================
LOGS_DIR = BASE_DIR / "logs"
LOG_LEVEL = "INFO"
