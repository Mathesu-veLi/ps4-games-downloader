import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent

# Telegram Settings
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
_allowed_users_raw = os.getenv("TELEGRAM_ALLOWED_USERS", "")
TELEGRAM_ALLOWED_USERS = [int(u.strip()) for u in _allowed_users_raw.split(",") if u.strip().isdigit()]

# LLM Provider Settings (desacoplado: gemini, kilo, groq, openrouter, ollama, deepseek, custom)
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "gemini").lower()
KILO_API_KEY = os.getenv("KILO_API_KEY", "")
LLM_API_KEY = os.getenv("LLM_API_KEY") or os.getenv("GEMINI_API_KEY", "")
if LLM_PROVIDER == "kilo" and KILO_API_KEY:
    LLM_API_KEY = KILO_API_KEY
LLM_MODEL = os.getenv("LLM_MODEL") or os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "")
LLM_FALLBACK_MODELS = [
    model.strip()
    for model in os.getenv("LLM_FALLBACK_MODELS", "").split(",")
    if model.strip()
]

# Catalog / Site Settings
SITE_BASE_URL = os.getenv("SITE_BASE_URL", "https://dlpsgame.com").rstrip("/")
DEFAULT_ARCHIVE_PASSWORD = os.getenv("DEFAULT_ARCHIVE_PASSWORD", "DLPSGAME.COM")

# Logging
_logs_dir_raw = os.getenv("LOGS_DIR", "logs")
LOGS_DIR = Path(_logs_dir_raw)
if not LOGS_DIR.is_absolute():
    LOGS_DIR = BASE_DIR / LOGS_DIR
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

# Storage & Paths
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "/mnt/HDD/Downloads/PS4"))
DIRECT_PACKAGE_INSTALLER_PATH = Path(
    os.getenv("DIRECT_PACKAGE_INSTALLER_PATH", "/home/veli/Documentos/DirectPackageInstaller/DirectPackageInstaller.Desktop")
)

# Network / PS4 Settings (defaulting to Settings.ini values)
PS4_IP = os.getenv("PS4_IP", "192.168.100.8")
PC_IP = os.getenv("PC_IP", "192.168.100.10")
PS4_PORT = int(os.getenv("PS4_PORT", "9090"))
DPI_PORT = int(os.getenv("DPI_PORT", "8080"))

# PS4 Hardware & Jailbreak Profile (para seleção inteligente de patches/updates)
PS4_MODEL = os.getenv("PS4_MODEL", "PS4 Slim")
PS4_FIRMWARE = os.getenv("PS4_FIRMWARE", "9.00")
PS4_HEN_VERSION = os.getenv("PS4_HEN_VERSION", "GoldHEN v2.4b18.3")

# Downloader Settings
ARIA2C_MAX_CONNECTIONS = int(os.getenv("ARIA2C_MAX_CONNECTIONS", "8"))
ARIA2C_SPLIT = int(os.getenv("ARIA2C_SPLIT", "8"))

# 1fichier-dl engine (https://github.com/Mathesu-veLi/1fichier-dl.git)
# Usado para baixar links 1fichier sem depender do navegador (Kitsune/Zen).
FICHIER_DL_CLI_DIR = Path(os.getenv("FICHIER_DL_CLI_DIR", os.path.expanduser("~/Projects/1fichier-dl-cli")))
FICHIER_DL_PROXY = os.getenv("FICHIER_DL_PROXY", "")  # ex: socks5h://127.0.0.1:1080 ou http://proxy:port
FICHIER_DL_PASSWORD = os.getenv("FICHIER_DL_PASSWORD", "")  # senha para arquivos protegidos do 1fichier
FICHIER_DL_TIMEOUT = int(os.getenv("FICHIER_DL_TIMEOUT", "60"))
FICHIER_DL_OVERWRITE = os.getenv("FICHIER_DL_OVERWRITE", "false").lower() in ("1", "true", "yes")
# Quando True, links 1fichier usam o engine do 1fichier-dl (resolve + download em um passo).
# Quando False, mantém o fluxo atual (Kitsune → aria2c/curl).
FICHIER_DL_USE_ENGINE = os.getenv("FICHIER_DL_USE_ENGINE", "true").lower() in ("1", "true", "yes")
