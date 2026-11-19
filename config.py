"""Configuração do PS4 Games Downloader.

Edite os valores abaixo para o seu ambiente/console.
Segredos (tokens, chaves de API e senhas) ficam no arquivo .env.
"""
import os
import socket
from enum import Enum
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent

# ===========================================================================
# SEGREDOS — lidos do .env (NÃO coloque valores aqui)
# ===========================================================================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
FICHIER_DL_PASSWORD = os.getenv("FICHIER_DL_PASSWORD", "")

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
PS4_IP = "192.168.100.8"
PS4_PORT = 9090
PS4_FIRMWARE = "9.00"
PS4_HEN_VERSION = "GoldHEN v2.4b18.3"

# IP do PC que roda o bot: defina uma string para fixar, ou None para detectar
_PC_IP_FIXO = None


def _detect_pc_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return ""


PC_IP = _PC_IP_FIXO or _detect_pc_ip()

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
DOWNLOAD_DIR = Path("/mnt/HDD/Downloads/PS4")
DIRECT_PACKAGE_INSTALLER_PATH = Path(
    "/home/veli/Documentos/DirectPackageInstaller/DirectPackageInstaller.Desktop"
)

# ===========================================================================
# DOWNLOADS (aria2c / 1fichier-dl)
# ===========================================================================
ARIA2C_MAX_CONNECTIONS = 8
ARIA2C_SPLIT = 8

FICHIER_DL_CLI_DIR = Path.home() / "Projects" / "1fichier-dl-cli"
FICHIER_DL_PROXY = ""  # ex: socks5h://127.0.0.1:1080
FICHIER_DL_TIMEOUT = 60
FICHIER_DL_OVERWRITE = False
FICHIER_DL_USE_ENGINE = True

# ===========================================================================
# KITSUNE / FALLBACK
# ===========================================================================
# Define se o fluxo de resolução usa o Kitsune (navegador Zen/Firefox aberto
# com a extensão Kitsune) ou o método sem navegador (httpx + patchright para
# Akirabox / fastforward para agregadores). Quando verdadeiro, o Kitsune é
# tentado primeiro e, em caso de erro, cai no método sem navegador.
USE_KITSUNE = os.getenv("USE_KITSUNE", "true").lower() == "true"

# ===========================================================================
# TURNSTILE (Akirabox via patchright + Chrome real) — usado no caminho sem Kitsune
# ===========================================================================
TURNSOLVE_HEADLESS = False
TURNSOLVE_VIRTUAL_DISPLAY = True
TURNSOLVE_BROWSER_TYPE = "chrome"  # chrome, msedge ou chromium
TURNSOLVE_PROFILE_DIR = BASE_DIR / ".browser-profile"
TURNSOLVE_USERAGENT = ""
TURNSOLVE_TIMEOUT = 60
TURNSOLVE_MAX_ATTEMPTS = 6

# ===========================================================================
# LOGS
# ===========================================================================
LOGS_DIR = BASE_DIR / "logs"
LOG_LEVEL = "INFO"
