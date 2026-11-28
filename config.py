"""Configuration for PS4 Games Downloader.

Edit the values below for your console and preferences.
Secrets (tokens and API keys) and machine-specific data (PS4 IP,
directories) are in the .env file — see .env.example.
"""
import os
import socket
from enum import Enum
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent


def _env_path(name: str, default: "Path | None" = None) -> "Path | None":
    """Reads a path from .env (accepts ~); returns `default` if empty."""
    raw = os.getenv(name, "").strip().strip('"').strip("'")
    return Path(raw).expanduser() if raw else default


# ===========================================================================
# SECRETS — read from .env (do NOT put values here)
# ===========================================================================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")

# ===========================================================================
# TELEGRAM
# ===========================================================================
# Authorized Telegram IDs (empty list = allows anyone).
# Read from .env: TELEGRAM_ALLOWED_USERS=123,456
_allowed_users_raw = os.getenv("TELEGRAM_ALLOWED_USERS", "")
TELEGRAM_ALLOWED_USERS = [
    int(u.strip()) for u in _allowed_users_raw.split(",") if u.strip().isdigit()
]

# ===========================================================================
# LLM — AI provider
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
# PS4 — console and local network
# ===========================================================================
class PS4Model(str, Enum):
    SLIM = "PS4 Slim"
    FAT = "PS4 Fat"
    PRO = "PS4 Pro"


PS4_MODEL = PS4Model.SLIM
PS4_PORT = 9090
PS4_FIRMWARE = "9.00"
PS4_HEN_VERSION = "GoldHEN v2.4b18.3"

# Console IP on the local network (required) — defined in .env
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


# IP of the PC running the bot: fix with PC_IP in .env or leave empty to detect
PC_IP = os.getenv("PC_IP", "").strip() or _detect_pc_ip()

# DirectPackageInstaller port
DPI_PORT = 8080

# ===========================================================================
# REMOTE PKG INSTALLER (RPI) — app homebrew rodando no PS4 (porta 12801)
# ===========================================================================
# Quando True, instala os .pkgs via Remote PKG Installer (HTTP do PS4 para o PC)
# em vez do DirectPackageInstaller.Desktop (bin loader server do GoldHEN).
# Isso evita o problema do bin loader server fechar após uma conexão.
PS4_RPI_ENABLED = os.getenv("PS4_RPI_ENABLED", "true").lower() == "true"

# Porta do Remote PKG Installer no PS4 (padrão 12801).
PS4_RPI_PORT = int(os.getenv("PS4_RPI_PORT", "12801"))

# Porta do servidor HTTP local no PC que serve os .pkgs para o PS4 baixar.
RPI_HTTP_PORT = int(os.getenv("RPI_HTTP_PORT", "8081"))

# Se True, chama /api/exit no PS4 após cada instalação para fechar o app limpo.
RPI_CALL_EXIT_ON_FINISH = os.getenv("RPI_CALL_EXIT_ON_FINISH", "false").lower() == "true"

# Se True, aguarda a conclusão da instalação via polling de progresso.
RPI_WAIT_FOR_COMPLETION = os.getenv("RPI_WAIT_FOR_COMPLETION", "true").lower() == "true"

# Tempo máximo total de espera pela instalação via RPI (segundos).
# Jogos grandes (40-80 GB) podem demorar bastante; padrão 1 hora.
RPI_INSTALL_TOTAL_TIMEOUT = int(os.getenv("RPI_INSTALL_TOTAL_TIMEOUT", "3600"))

# ===========================================================================
# VERSION PREFERENCES — language and region used by LLM in selection
# ===========================================================================
class Region(str, Enum):
    USA = "USA"
    EUR = "EUR"
    JPN = "JPN"
    ASIA = "ASIA"


# Desired language for audio/voice and subtitles, as free text (goes directly to the
# LLM prompt). Ex.: "Portuguese (PT-BR)", "English", "Spanish", "Japanese".
PREFERRED_LANGUAGE = "Português (PT-BR)"

# Regions in order of preference: the first is preferred and the following
# serve as tie-breaker. Ex.: [Region.JPN, Region.ASIA, Region.USA, Region.EUR]
PREFERRED_REGIONS = [Region.USA, Region.EUR, Region.JPN, Region.ASIA]

# ===========================================================================
# STORAGE
# ===========================================================================
# Minimum free space (GB) in DOWNLOAD_DIR to accept a new request. A large game
# can exceed 40 GB and .rar extraction needs extra space.
MIN_FREE_SPACE_GB = 60

# Paths on your machine — defined in .env
DOWNLOAD_DIR = _env_path("DOWNLOAD_DIR", BASE_DIR / "downloads")
DIRECT_PACKAGE_INSTALLER_PATH = _env_path("DIRECT_PACKAGE_INSTALLER_PATH")

# Calculates and logs the SHA-256 of each .pkg before sending it to the PS4 (useful for
# comparing with the page hash, if any). Reading packages of dozens of GB takes
# a few minutes, so it stays off by default.
VERIFY_PKG_HASH = False

# ===========================================================================
# DOWNLOADS (aria2c / 1fichier-dl)
# ===========================================================================
ARIA2C_MAX_CONNECTIONS = 8
ARIA2C_SPLIT = 8

# How aria2c allocates the file before downloading (--file-allocation):
#   "auto"     -> "none" + in-order pieces on NTFS, "falloc" on any other filesystem
#   "falloc"   -> pre-allocates with fallocate(2) (fast, contiguous; fails on ntfs3)
#   "none"     -> no pre-allocation
#   "prealloc" -> writes zeros up front (slow on a 40 GB file, but safe on NTFS)
#   "trunc"    -> truncates to the final size
# Machine-specific, so it comes from .env (default: "auto").
ARIA2C_FILE_ALLOCATION = os.getenv("ARIA2C_FILE_ALLOCATION", "auto").strip().lower()

FICHIER_DL_CLI_DIR = _env_path("FICHIER_DL_CLI_DIR", Path.home() / "Projects" / "1fichier-dl-cli")

# ===========================================================================
# KITSUNE / FALLBACK
# ===========================================================================
# Defines whether the resolution flow uses Kitsune (open Zen/Firefox browser
# with the Kitsune extension) or the browserless method (httpx + patchright for
# Akirabox / fastforward for aggregators). When true, Kitsune is tried first
# and, on error, falls back to the browserless method.
USE_KITSUNE = True

# ===========================================================================
# LOGS
# ===========================================================================
LOGS_DIR = BASE_DIR / "logs"
LOG_LEVEL = "INFO"
