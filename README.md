# PS4 Games Downloader

[![CI](https://github.com/Mathesu-veLi/ps4-games-downloader/actions/workflows/ci.yml/badge.svg)](https://github.com/Mathesu-veLi/ps4-games-downloader/actions/workflows/ci.yml)

Telegram (and CLI) bot that automates the full path of a PS4 game: **catalog search → best version selection by LLM → link resolution → download → extraction → remote console installation**.

You send the game name (e.g., `Bloodborne`) and the rest happens on its own, with download progress and queue right in the chat.

> **Warning:** this project automates download and installation tools; downloaded content and its use are the responsibility of whoever runs it. Use only with games you have the right to use and respecting your country's law.

## Table of Contents

- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Usage](#usage)
- [LLM Providers](#llm-providers)
- [Download strategy](#download-strategy)
- [Logs](#logs)
- [Tests and diagnostics](#tests-and-diagnostics)
- [Project structure](#project-structure)
- [Troubleshooting](#troubleshooting)
- [License](#license)

## How it works

```mermaid
flowchart LR
    A[Request<br/>Telegram / CLI] --> B[Catalog search]
    B --> C[LLM chooses version,<br/>update and DLCs]
    C --> D[Resolves links<br/>Akirabox / 1fichier / shorteners]
    D --> E[Download<br/>aria2c / curl / 1fichier-dl]
    E --> F[Extraction<br/>unrar / 7z]
    F --> G[PS4 installation<br/>Remote PKG Installer<br/>(fallback: DirectPackageInstaller)]
```

1. **Search**: searches for the game in the catalog (`catalog.py`), with query variations and results sorted by relevance.
2. **LLM curation**: `candidates.py` formats candidate posts into blocks per version and `llm_parser.py` asks the model to choose, in this priority order:
   1. dubbing in the **preferred language**;
   2. subtitles in the preferred language;
   3. tiebreak by **preferred region** (and by the most complete edition);
   4. **Akirabox** server.

   The language and region order come from `PREFERRED_LANGUAGE` and `PREFERRED_REGIONS` in `config.py` (see [Language and region](#language-and-region)). The model also returns the most suitable update for your console/firmware, the DLCs and the password for each version's files.
3. **Link resolution** (`resolver.py`): converts pages into direct URLs.
   - **Kitsune first**: with `USE_KITSUNE = True` in `config.py` (default), the bot tries to resolve via the open browser with the Kitsune extension. If Kitsune fails (e.g., browser closed), it automatically falls back to the no-browser method below.
   - No-browser method, for Akirabox: direct HTTP; when the page only releases the link after Cloudflare Turnstile, it opens a real Chromium via [patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python) (`turnstile_solver.py`). Folders (`/folder`) are expanded into one link per file.
   - Aggregator shortened links: resolved via HTTP (`fastforward.py`).
   - 1fichier: uses the [1fichier-dl-cli](https://github.com/Mathesu-veLi/1fichier-dl) engine (optional).
4. **Download** (`downloader.py`, `item_downloader.py`): see [Download strategy](#download-strategy).
5. **Extraction** (`extractor.py`): extracts `.rar` (including multi-part), `.zip` and `.7z` with the password provided by the LLM and deletes the archives to free disk space.
6. **Installation** (`ps4_installer.py`): before sending, `pkg_verify.py` checks each `.pkg` (header, complete download and, optionally, SHA-256); then it checks if the PS4 is online and installs Base → Update → DLCs.

   By default it uses **Remote PKG Installer** (homebrew running on the PS4, port 12801): the PC serves the `.pkg` via a local HTTP server and the PS4 downloads and installs it itself. This avoids the GoldHEN bin loader server, which closes after a single connection and needs to be toggled.

   Set `PS4_RPI_ENABLED=false` in `.env` to fall back to `DirectPackageInstaller.Desktop` (the original PC-side sender). If the console is off, the bot warns on Telegram and waits for you to turn it on via a button.

Fully downloaded `.pkg` packages already in the game folder are skipped; interrupted downloads (`.aria2` / `.unfinished` files) are resumed.

## Requirements

**System (Linux):**

| Program | For what |
| :--- | :--- |
| `aria2c`, `curl` | package download |
| `unrar`, `7z` | extraction |
| Python 3.10+ | execution (`venv` recommended) |
| Firefox-based browser (Zen, Floorp...) with Kitsune extension *(optional)* | first option to resolve links; without it the bot uses the no-browser method |
| patchright Chromium (`patchright install chromium`) | Akirabox Turnstile in no-browser method |
| `Xvfb` *(optional)* | hide Chromium window during Turnstile |
| [DirectPackageInstaller](https://github.com/marcussacana/DirectPackageInstaller) | remote installation on PS4 |
| [1fichier-dl-cli](https://github.com/Mathesu-veLi/1fichier-dl) *(optional)* | 1fichier links |

**Accounts and console:**

- Token of a Telegram bot (via [@BotFather](https://t.me/BotFather));
- API key of an [LLM provider](#llm-providers) (or local Ollama);
- PS4 with *homebrew enabler* and DirectPackageInstaller accessible on the local network.

## Installation

```bash
git clone <repository-url> ps4-games-downloader
cd ps4-games-downloader

python3 -m venv .venv
source .venv/bin/activate
pip install -e .
patchright install chromium   # browser used in Akirabox Turnstile

cp .env.example .env
```

For 1fichier (optional):

```bash
git clone https://github.com/Mathesu-veLi/1fichier-dl.git ~/Projects/1fichier-dl-cli
```

## Configuration

Configuration is divided into two places:

- **`.env`** — secrets and machine-specific data, such as IP and directories (never versioned; template in `.env.example`);
- **`config.py`** — project preferences and values (console, language, LLM, limits).

### `.env`

| Variable | Description |
| :--- | :--- |
| `TELEGRAM_BOT_TOKEN` | bot token |
| `TELEGRAM_ALLOWED_USERS` | authorized IDs, comma-separated. **Empty = anyone can use the bot**; always fill in |
| `LLM_API_KEY` | LLM provider API key |
| `PS4_IP` | PS4 IP on the local network (**required**) |
| `PC_IP` | IP of the PC running the bot (empty = detected automatically) |
| `DOWNLOAD_DIR` | download folder (default: project's `downloads/`) |
| `DIRECT_PACKAGE_INSTALLER_PATH` | `DirectPackageInstaller.Desktop` executable (**required** when `PS4_RPI_ENABLED=false`) |
| `FICHIER_DL_CLI_DIR` | 1fichier-dl-cli clone (optional; default `~/Projects/1fichier-dl-cli`) |
| `ARIA2C_FILE_ALLOCATION` | aria2c file allocation: `auto` (default), `falloc`, `none`, `prealloc` or `trunc`. `auto` skips pre-allocation on NTFS |
| `PS4_RPI_ENABLED` | Use Remote PKG Installer on PS4 instead of DirectPackageInstaller (default: `true`) |
| `PS4_RPI_PORT` | Remote PKG Installer port on the PS4 (default: `12801`) |
| `RPI_HTTP_PORT` | Local HTTP server port on the PC serving `.pkg` files (default: `8081`) |
| `RPI_CALL_EXIT_ON_FINISH` | Call `/api/exit` on the PS4 after each install (default: `false`) |
| `RPI_WAIT_FOR_COMPLETION` | Poll progress until installation completes (default: `true`) |

Paths accept `~`. There is no global password for files: each file uses the password described on the game's own page, which the LLM extracts.

### `config.py`

| Group | Main options |
| :--- | :--- |
| Console | `PS4_MODEL`, `PS4_PORT`, `PS4_FIRMWARE`, `PS4_HEN_VERSION`, `DPI_PORT` |
| Language and region | `PREFERRED_LANGUAGE`, `PREFERRED_REGIONS` |
| Storage | `MIN_FREE_SPACE_GB`, `VERIFY_PKG_HASH` |
| Download | `ARIA2C_MAX_CONNECTIONS`, `ARIA2C_SPLIT` |
| Link resolution | `USE_KITSUNE` |
| LLM | `LLM_PROVIDER`, `LLM_MODEL`, `LLM_BASE_URL`, `LLM_FALLBACK_MODELS` |
| Logs | `LOGS_DIR`, `LOG_LEVEL` |

Turnstile parameters (Chromium visible on virtual display, profile in `.browser-profile/`, 60 s timeout) and 1fichier-dl parameters (no proxy, no overwrite) are fixed in code, because there is no reason for users to adjust them.

### Language and region

```python
# config.py
PREFERRED_LANGUAGE = "Portuguese (PT-BR)"   # free text: "English", "Spanish", "Japanese"...
PREFERRED_REGIONS = [Region.USA, Region.EUR, Region.JPN, Region.ASIA]  # first one is preferred
```

Both values go directly into the LLM prompt, so they apply to dubbing, subtitles and region tiebreak. Example for those who prefer Japanese versions: `PREFERRED_REGIONS = [Region.JPN, Region.ASIA, Region.USA, Region.EUR]`.

### `USE_KITSUNE`

`True` (default) tries Kitsune first; if it fails (e.g., with the browser closed), the bot uses the no-browser method. `False` goes directly to the no-browser method. It's in `config.py` because it's not a secret.

Set at least `PS4_IP` and `DIRECT_PACKAGE_INSTALLER_PATH` in `.env` and adjust `PS4_MODEL` and `PS4_FIRMWARE` in `config.py`. To find the installer:

```bash
find / -name "DirectPackageInstaller.Desktop" 2>/dev/null
```

On startup, the program validates system binaries and configured paths and lists what is missing.

## Usage

### Telegram bot

```bash
./start_bot.sh     # starts in the background (PID in bot.pid, output in bot.log)
./stop_bot.sh      # stops the bot and ongoing downloads of this project
```

Or in the foreground:

```bash
.venv/bin/python main.py --bot
```

Commands are registered in Telegram's "/" menu automatically on startup.

| Command | Action |
| :--- | :--- |
| *(free text)* | name of the game to download and install |
| `/queue` | current orders and pending orders |
| `/cancel` | cancels your orders (interrupts current download and removes queued ones) |
| `/status` | PS4 connection and free space on destination |
| `/start`, `/help` | instructions and command list |

**Queue and space:** orders are processed one at a time, in order of arrival; whoever orders while another download is in progress receives their queue position. Before accepting (and starting) an order, the bot checks there is at least `MIN_FREE_SPACE_GB` free in `DOWNLOAD_DIR`.

**Notifications:** when downloads of a game finish, the bot sends a new message, which generates a notification on the phone. The "Cancel download" button also interrupts installation on PS4.

### CLI

```bash
.venv/bin/python main.py "Bloodborne"
```

### systemd service (optional)

```ini
# ~/.config/systemd/user/ps4-downloader.service
[Unit]
Description=PS4 Games Downloader (Telegram bot)
After=network-online.target

[Service]
WorkingDirectory=%h/Projects/ps4-games-downloader
ExecStart=%h/Projects/ps4-games-downloader/.venv/bin/python main.py --bot
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now ps4-downloader
```

## LLM Providers

Set `LLM_PROVIDER` in `config.py` (and the key in `LLM_API_KEY`, in `.env`):

| `LLM_PROVIDER` | Note |
| :--- | :--- |
| `gemini` | Google AI Studio (free tier) |
| `kilo` | Kilo AI Gateway (authenticates with `X-API-Key` header); project default |
| `groq` | Groq Cloud |
| `openrouter` | OpenRouter (`:free` models) |
| `ollama` | 100% local, no key |
| `deepseek` | DeepSeek |
| *(other)* | any OpenAI-compatible API via `LLM_BASE_URL` |

`LLM_FALLBACK_MODELS` defines a chain of alternative models from the same provider, used when the main one fails.

## Download strategy

PS4 packages often exceed 40 GB, so the focus is speed and resume:

1. **`aria2c` with 8 connections**, browser headers and resume via `.aria2` file.
2. If it fails without progress, a probe with **`curl`** separates *expired link* from *aria2c refusal*.
3. New attempt of `aria2c` directly on the final URL of redirects.
4. **`curl`** (1 connection, with resume) as last resort.

Details that matter:

- **Akirabox**: the gateway (`akirabox.com/download/...`) redirects to a signed URL on the CDN. If aria2c itself follows this redirect, the CDN responds 403; that's why `curl` resolves the redirect first and aria2c starts directly on the CDN.
- The real HTTP status of each failure appears in the log (`code 22 (HTTP 403)`). A new link is only requested when the server refuses the link also for `curl`.
- Tokens and cookies are masked in logs.
- **NTFS destination (`ntfs3` or ntfs-3g)**: pre-allocating with `fallocate` fails on the in-kernel `ntfs3` driver for files of tens of GB (`fallocate failed ... Invalid argument` in the aria2c output) and can leave the file unreadable. With `ARIA2C_FILE_ALLOCATION=auto` the downloader detects NTFS and uses `--file-allocation=none --stream-piece-selector=inorder`, so the connections write close to the end of what is already on disk; if `fallocate` fails anyway, it retries without pre-allocation. On a nearly full mechanical HD `none` can fragment the file; if the speed drops, try `ARIA2C_FILE_ALLOCATION=prealloc` (slow start, safe on NTFS).

## Logs

Each order generates a file in `logs/`:

```
logs/Bloodborne-21-11-2026-19-37-12.log
```

In chronological order, it records: environment context (console, firmware, LLM, network, free space), search and candidate pages, formatted posts sent to the LLM (only prompt size is recorded) and the raw response, version/update/DLCs chosen with justifications, resolved URLs, executed commands, times of each step, stacktrace in case of error and the final result.

## Tests and diagnostics

```bash
python3 -m unittest discover -s tests
```

The suite (184 tests) uses doubles for network, browser, Kitsune, Telegram and 1fichier-dl. Tests that depend on `aria2c` and `curl` are skipped when they are not installed.

Lint uses [ruff](https://docs.astral.sh/ruff/) (configured in `pyproject.toml`):

```bash
pip install -e ".[dev]"
ruff check .
```

The `.github/workflows/ci.yml` workflow runs ruff and tests on every push and pull request.

To understand refusals (403/429) without downloading the file:

```bash
python3 scripts/akirabox_diagnostics.py "<Akirabox page URL>" \
    --browser-ua "<your browser's navigator.userAgent>"

python3 scripts/akirabox_diagnostics.py --direct-url "<direct link>" [--cookie name=value]
```

The script shows the server response for each combination of tool, User-Agent and cookies.

## Project structure

```
main.py                  entry point (CLI and --bot)
bot.py                   Telegram bot: commands, progress, notifications
job_queue.py             FIFO order queue and cancellation
catalog.py               catalog search
candidates.py            candidate post formatting
llm_parser.py            LLM providers and version choice
resolver.py              link resolution (Akirabox, 1fichier, shortened links)
turnstile_solver.py      Turnstile via real Chromium (patchright), used in no-browser method
fastforward.py           HTTP resolution of shortened links
downloader.py            aria2c / curl, probes and resume
fichier_downloader.py    1fichier-dl-cli engine
item_downloader.py       item download shared between bot and CLI
extractor.py             unrar / 7z
ps4_installer.py         DirectPackageInstaller and PS4 check
pkg_verify.py            .pkg verification before sending
logger_utils.py          per-request logs, with secret masking
telegram_utils.py        Markdown escaping and failure-tolerant editing
config.py                project preferences (reads .env)
pyproject.toml           direct dependencies and ruff configuration
.github/workflows/       CI (ruff and tests)
scripts/                 diagnostic tools
tests/                   automated tests
start_bot.sh stop_bot.sh background bot control
```

## Troubleshooting

| Symptom | What to check |
| :--- | :--- |
| `Environment not ready` on startup | install the cited binary or fix the path in `config.py` |
| HTTP 403 on download | run `scripts/akirabox_diagnostics.py`; expired link and IP blocking have different signs in the log |
| `Kitsune failed ... Trying no-browser method` in log | expected when browser is not open; open it with the extension to use Kitsune or set `USE_KITSUNE = False` in `config.py` |
| Turnstile doesn't pass | confirm you ran `patchright install chromium` and, on Linux, `Xvfb` (the window opens on a virtual display); see `akirabox-turnstile-*` files saved in `logs/` |
| `Insufficient space` when ordering a game | free space in `DOWNLOAD_DIR` or adjust `MIN_FREE_SPACE_GB` |
| `File did not pass verification` | the `.pkg` is incomplete or corrupted: delete it from the game folder and order again |
| `PS4_IP not configured` on startup | set `PS4_IP` in `.env` |
| `ls`/`rm` answer *Invalid argument* for a file in `DOWNLOAD_DIR` (NTFS) | the NTFS entry is corrupted: `dmesg \| grep ntfs3` shows `failed to extend initialized size`. Stop `aria2c` (`pkill aria2c`), unmount and run `chkdsk /f` on Windows; `ntfsfix` only clears the dirty flag |
| PS4 does not receive the package | `/status` on the bot; check `PS4_IP`, `PS4_PORT` and DirectPackageInstaller |

## Contribuindo

Contribuições são bem-vindas! Se quiser corrigir bugs, melhorar a documentação, adicionar novos provedores de LLM ou suporte a mais hosts de download, dê uma olhada no [CONTRIBUTING.md](CONTRIBUTING.md).

Antes de enviar um Pull Request, abra uma issue para discutir a mudança (especialmente para mudanças grandes) e rode os testes e o linter:

```bash
python3 -m unittest discover -s tests
pip install -e ".[dev]"
ruff check .
```

Não versione segredos (`.env`) nem arquivos grandes/logs (`.pkg`, `.rar`, `.zip`, `.7z`, `logs/`, `*.log`, `*.pid`).

## License

Distributed under the license described in [LICENSE](LICENSE).
