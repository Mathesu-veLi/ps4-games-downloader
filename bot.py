import asyncio
import logging
import re
import shutil
from pathlib import Path
from typing import Optional

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import catalog
import config
import extractor
import item_downloader
import llm_parser
import ps4_http_server
import ps4_installer
import ps4_rpi_client
import resolver
from job_queue import STATUS_RUNNING, Job, JobQueue
from logger_utils import GameLogger
from pkg_verify import PkgVerificationError
from telegram_utils import md_escape, safe_edit
import install_state

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
# httpx logs the full Telegram API URLs, including the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# Queue or state of pending installations waiting for PS4 to turn on
pending_installations = {}

# Active download cancellation events by user_id
active_downloads: dict[int, asyncio.Event] = {}

# Request queue: one game at a time
job_queue = JobQueue()

# Dedicated log file to track cancel button clicks
CANCEL_LOG_FILE = Path(__file__).resolve().parent / "cancel_clicks.log"


def _log_cancel_click(user_id: int, event_found: bool) -> None:
    """Logs each Cancel button click in cancel_clicks.log."""
    try:
        from datetime import datetime
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{timestamp}] user_id={user_id} event_found={event_found}\n"
        with open(CANCEL_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception as e:
        logger.warning(f"Could not write to cancel_clicks.log: {e}")


# Bot commands: registered in Telegram ("/" menu) and listed in help.
# /status already covers PS4 and disk space, so there are no separate /space or /ps4 commands.
BOT_COMMANDS = [
    BotCommand("start", "Shows instructions"),
    BotCommand("help", "Lists commands"),
    BotCommand("status", "PS4 and disk status"),
    BotCommand("queue", "Shows orders in queue"),
    BotCommand("cancel", "Cancels your orders"),
]


def commands_help() -> str:
    return "\n".join(f"/{c.command} - {c.description}" for c in BOT_COMMANDS)


def is_user_authorized(user_id: int) -> bool:
    if not config.TELEGRAM_ALLOWED_USERS:
        return True
    return user_id in config.TELEGRAM_ALLOWED_USERS


def item_already_downloaded(item_name: str, pkg_names: list[str]) -> bool:
    """Checks if a .pkg already exists downloaded for this item.

    `pkg_names` are the names (in lowercase) of the full .pkg files in the folder.
    """
    item_lower = item_name.lower()
    # For "Jogo Base": any .pkg that does not contain "update" or "dlc"
    if item_lower == "jogo base":
        return any("update" not in n and "dlc" not in n for n in pkg_names)
    # For updates: .pkg that contains "update"
    if "update" in item_lower:
        return any("update" in n for n in pkg_names)
    # For DLCs ("DLC 1", "DLC 2"...): DLC N only counts as downloaded when at least
    # N .pkg files of DLC already exist. Previously, a single DLC .pkg caused all
    # queue DLCs to be skipped.
    if "dlc" in item_lower:
        dlc_pkgs = [n for n in pkg_names if "dlc" in n]
        match = re.search(r"(\d+)\s*$", item_lower)
        needed = int(match.group(1)) if match else 1
        return len(dlc_pkgs) >= needed
    return False


async def notify(context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str) -> None:
    """Sends a new message (which generates a phone notification, unlike editing)."""
    try:
        await context.bot.send_message(chat_id=chat_id, text=text, parse_mode="Markdown")
    except Exception as exc:
        logger.warning(f"Could not send notification: {exc}")


def free_space_gb(path: Path) -> int:
    """Free space, in whole GB, on the disk where `path` is located (creates the folder if needed)."""
    path.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(path).free // (2**30)


def low_space_message(free_gb: int) -> str:
    return (
        f"💾 **Insufficient space:** {free_gb} GB free remaining in `{config.DOWNLOAD_DIR}` "
        f"and the configured minimum is {config.MIN_FREE_SPACE_GB} GB.\n"
        "Free up space and send the request again."
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_user_authorized(user.id):
        await update.message.reply_text("⛔ You are not authorized to use this bot.")
        return

    msg = (
        f"👋 Hello, {user.first_name}!\n\n"
        "🎮 **PS4 Game Downloader & Installer Bot**\n\n"
        "Just send me the name of a PS4 game you want to download (e.g. `Bloodborne`).\n\n"
        "🔍 I will search your site's catalog\n"
        f"🧠 I will select the best version with audio/subtitles in {md_escape(config.PREFERRED_LANGUAGE)} and Akirabox server\n"
        "🔗 I will resolve the direct link via HTTP\n"
        f"⬇️ I will download at high speed to `{config.DOWNLOAD_DIR}`\n"
        "📦 I will extract and remove compressed files\n"
        "🚀 And I will install it directly on your PS4 via DirectPackageInstaller!\n\n"
        "Available commands:\n"
        f"{commands_help()}"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_user_authorized(user.id):
        return

    # Check disk space on HDD
    hdd_path = config.DOWNLOAD_DIR
    hdd_path.mkdir(parents=True, exist_ok=True)
    total, used, free = shutil.disk_usage(hdd_path)
    free_gb = free // (2**30)
    total_gb = total // (2**30)

    # Check PS4
    ps4_online = ps4_installer.is_ps4_online()
    ps4_status = "🟢 Online" if ps4_online else "🔴 Offline"

    msg = (
        "📊 **System Status:**\n\n"
        f"🕹️ **PS4 ({config.PS4_IP}):** {ps4_status}\n"
        f"💻 **PC Host:** {config.PC_IP}\n"
        f"💾 **Free disk space:** {free_gb} GB of {total_gb} GB\n"
        f"📁 **Download folder:** `{config.DOWNLOAD_DIR}`\n"
        f"🌐 **Catalog site:** `https://dlpsgame.com`"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def space_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_user_authorized(user.id):
        return

    free_gb = free_space_gb(config.DOWNLOAD_DIR)
    total_gb = shutil.disk_usage(config.DOWNLOAD_DIR).total // (2**30)
    enough = "✅" if free_gb >= config.MIN_FREE_SPACE_GB else "⚠️ below the minimum"
    await update.message.reply_text(
        f"💾 **Disk space:** {free_gb} GB free of {total_gb} GB {enough}\n"
        f"📁 `{config.DOWNLOAD_DIR}`\n"
        f"Minimum for new requests: {config.MIN_FREE_SPACE_GB} GB",
        parse_mode="Markdown",
    )


async def ps4_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_user_authorized(user.id):
        return

    online = await asyncio.to_thread(ps4_installer.is_ps4_online)
    status = "🟢 Online" if online else "🔴 Offline or inaccessible"
    await update.message.reply_text(f"🕹️ **PS4 ({config.PS4_IP or 'IP not configured'}):** {status}", parse_mode="Markdown")


async def queue_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_user_authorized(user.id):
        return

    jobs = job_queue.jobs()
    if not jobs:
        await update.message.reply_text("📭 The queue is empty.")
        return

    lines = ["📋 **Request queue:**\n"]
    waiting_number = 0
    for job in jobs:
        owner = " (yours)" if job.user_id == user.id else ""
        if job.status == STATUS_RUNNING:
            lines.append(f"▶️ {md_escape(job.query)}{owner} — in progress")
        else:
            waiting_number += 1
            lines.append(f"{waiting_number}. {md_escape(job.query)}{owner}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_user_authorized(user.id):
        return

    result = job_queue.cancel_user(user.id)
    if result.nothing:
        await update.message.reply_text("ℹ️ You have no requests in progress or in the queue.")
        return

    # Interrupts the download that is running now (if it has already started)
    event = active_downloads.get(user.id)
    if event:
        event.set()

    parts = []
    if result.running_cancelled:
        parts.append("the request in progress was interrupted")
    if result.waiting_removed:
        parts.append(f"{result.waiting_removed} request(s) left the queue")
    await update.message.reply_text("⏹️ " + " and ".join(parts).capitalize() + ".")


async def handle_game_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Entry of game requests: queues them and processes one at a time."""
    user = update.effective_user
    if not is_user_authorized(user.id):
        await update.message.reply_text("⛔ You are not authorized to use this bot.")
        return

    query = (update.message.text or "").strip()
    if not query:
        return

    free_gb = free_space_gb(config.DOWNLOAD_DIR)
    if free_gb < config.MIN_FREE_SPACE_GB:
        await update.message.reply_text(low_space_message(free_gb), parse_mode="Markdown")
        return

    job = job_queue.add(user.id, query)
    ahead = job_queue.position(job)
    if ahead:
        await update.message.reply_text(
            f"⏳ `{query}` entered the queue (position {ahead}). Use /queue to track "
            "or /cancel to give up.",
            parse_mode="Markdown",
        )

    if not await job_queue.acquire(job):
        await update.message.reply_text(f"🗑️ `{query}` was removed from the queue.", parse_mode="Markdown")
        return
    try:
        # While waiting, the front request may have occupied the disk: check again.
        free_gb = free_space_gb(config.DOWNLOAD_DIR)
        if free_gb < config.MIN_FREE_SPACE_GB:
            await update.message.reply_text(low_space_message(free_gb), parse_mode="Markdown")
            return
        await _process_game_request(update, context, job)
    finally:
        job_queue.release(job)


async def _process_game_request(update: Update, context: ContextTypes.DEFAULT_TYPE, job: Job):
    user = update.effective_user
    query = job.query

    user_info = f"{user.full_name} (ID: {user.id}"
    if user.username:
        user_info += f", @{user.username}"
    user_info += ")"

    glog = GameLogger(query, user_info=user_info)
    finish_status = "IN PROGRESS"
    finish_summary = None
    status_msg = None

    glog.log(f"Request received from {user_info}: '{query}'")

    try:
        status_msg = await update.message.reply_text(
            f"🔍 Searching `{query}` in catalog...", parse_mode="Markdown"
        )

        # 1. Search games
        glog.section("1. Catalog search")
        results = await catalog.search_games(query, limit=3)
        if not results:
            glog.log(f"No game found for '{query}'.")
            finish_status = "NO RESULTS"
            await safe_edit(status_msg, f"❌ No game found for search: `{query}`.", parse_mode="Markdown")
            return

        glog.log_json("Results found", results)
        titles_found = "\n".join(f"• {r['title']}" for r in results)
        await safe_edit(
            status_msg,
            f"🔍 **{len(results)} candidates found:**\n{titles_found}\n\n🧠 Comparing editions, languages and patches with LLM...",
            parse_mode="Markdown"
        )

        # 2. Gets candidate page content in parallel
        glog.section("2. Loading candidate pages")
        candidate_pages = await asyncio.gather(*[catalog.get_game_page_content(r["url"]) for r in results])
        for page in candidate_pages:
            glog.log(
                f"Page loaded: {page['title']} ({page['url']}) - "
                f"{len(page.get('raw_html', ''))} HTML characters"
            )

        # 3. LLM analyzes and compares pages to select best version
        glog.section("3. Analysis and version choice by LLM")
        parsed = llm_parser.parse_game_candidates(candidate_pages, query)
        glog.log_json("Winning version returned by LLM", parsed)
        glog.log(f"Summary: {parsed.title} ({parsed.cusa} - {parsed.region}) | "
                 f"Update: {parsed.update_title or 'none'}")
        finish_summary = f"{parsed.title} ({parsed.cusa})"

        audio_str = md_escape(", ".join(parsed.audio_languages)) if parsed.audio_languages else "Not specified"
        sub_str = md_escape(", ".join(parsed.subtitle_languages)) if parsed.subtitle_languages else "Not specified"

        summary_text = (
            f"🎮 **Selected Version:** {md_escape(parsed.title)}\n"
            f"🆔 **CUSA:** `{parsed.cusa}` | **Region:** {md_escape(parsed.region)}\n"
            f"🗣️ **Audio:** {audio_str}\n"
            f"💬 **Subtitles:** {sub_str}\n"
            f"📦 **Update:** {md_escape(parsed.update_title or 'Update Selected')}\n"
        )

        await safe_edit(status_msg, summary_text, parse_mode="Markdown")

        if job.cancelled:
            glog.log("Request cancelled by user before starting downloads.")
            finish_status = "USER_CANCELLED"
            await safe_edit(status_msg, f"{summary_text}\n\n⏹️ **Request cancelled.**", parse_mode="Markdown")
            return

        # Download server priority:
        #   0 = Akirabox (preferred: stable direct links, Turnstile resolved automatically)
        #   50 = Other direct servers (downloadgameps3, vikingfile, etc.)
        #   99 = 1fichier (last option: speed limit, requires waiting)
        _SERVER_PRIORITY = {
            "akirabox": 0,
            "1fichier": 99,
        }

        def _server_priority(url: str) -> int:
            url_l = url.lower()
            for name, prio in _SERVER_PRIORITY.items():
                if name in url_l:
                    return prio
            return 50

        def _is_valid_http_url(url: str) -> bool:
            """Accepts only real http(s) URLs; ignores text without a link or placeholders."""
            if not url or not isinstance(url, str):
                return False
            u = url.strip()
            return u.startswith("http://") or u.startswith("https://")

        def _server_name(url: str) -> str:
            """Returns the friendly name of the download server from the URL."""
            u = url.lower()
            if "akirabox" in u:
                return "Akirabox"
            if "1fichier" in u:
                return "1fichier"
            if "vikingfile" in u:
                return "VikingFile"
            if "downloadgameps3" in u:
                return "DownloadGamePS3"
            if "mediafire" in u:
                return "MediaFire"
            if "mega.nz" in u:
                return "MEGA"
            if "uptobox" in u:
                return "Uptobox"
            return "other server"

        # Exclusive folder for this game on HDD
        safe_title = "".join(c for c in parsed.title if c.isalnum() or c in (" ", "_", "-")).strip()
        game_dir = config.DOWNLOAD_DIR / safe_title
        game_dir.mkdir(parents=True, exist_ok=True)

        # Check which files already exist in destination folder to avoid downloading again
        existing_pkgs = [f for f in game_dir.glob("*.pkg") if f.stat().st_size > 1024]
        # .pkg files that have a corresponding .aria2 indicate an interrupted download
        # (aria2c did not finish writing). These do not count as completed.
        # Normalize stems removing both extensions (.aria2 and .pkg) so that
        # comparison with the .pkg stem (which has no extension) works.
        incomplete_pkg_stems = set()
        for f in game_dir.glob("*.aria2"):
            name = f.name
            if name.endswith(".aria2"):
                name = name[:-len(".aria2")]
            if name.endswith(".pkg"):
                name = name[:-len(".pkg")]
            incomplete_pkg_stems.add(name.lower())

        # .unfinished files (downloads interrupted by the 1fichier-dl engine)
        unfinished_stems = set()
        for f in game_dir.glob("*.unfinished"):
            name = f.name
            if name.endswith(".unfinished"):
                name = name[:-len(".unfinished")]
            unfinished_stems.add(name.lower())

        existing_pkg_names = [
            f.name.lower() for f in existing_pkgs
            if f.stem.lower() not in incomplete_pkg_stems and f.stem.lower() not in unfinished_stems
        ]

        def _already_downloaded(item_name: str) -> bool:
            return item_already_downloaded(item_name, existing_pkg_names)

        # Prepares the list of items to download: (name, url)
        download_queue = []
        already_downloaded_items: list[str] = []
        if parsed.game_base_url and _is_valid_http_url(parsed.game_base_url):
            if not _already_downloaded("Jogo Base"):
                download_queue.append(("Jogo Base", parsed.game_base_url))
            else:
                glog.log(
                    "Jogo Base already exists in folder, skipping download.",
                    section="download",
                )
                already_downloaded_items.append("Jogo Base [already downloaded]")
        if parsed.update_url and _is_valid_http_url(parsed.update_url):
            update_label = parsed.update_title or "Update"
            if not _already_downloaded(update_label):
                download_queue.append((update_label, parsed.update_url))
            else:
                glog.log(
                    f"{update_label} already exists in folder, skipping download.",
                    section="download",
                )
                already_downloaded_items.append(f"{update_label} [already downloaded]")
        for idx, dlc_url in enumerate(parsed.dlc_urls, start=1):
            if _is_valid_http_url(dlc_url):
                dlc_label = f"DLC {idx}"
                if not _already_downloaded(dlc_label):
                    download_queue.append((dlc_label, dlc_url))
                else:
                    glog.log(
                        f"{dlc_label} already exists in folder, skipping download.",
                        section="download",
                    )
                    already_downloaded_items.append(f"{dlc_label} [already downloaded]")

        ordered_pkg_files = []
        failed_items: list[str] = []
        completed_items: list[str] = []
        download_cancelled = False

        if not download_queue:
            if already_downloaded_items:
                glog.log("All items have already been downloaded previously. Proceeding to installation on PS4.", section="download")
                # Uses PKGs already existing in folder for direct installation on PS4
                ordered_pkg_files = existing_pkgs[:]
                glog.log(
                    f"PKGs found for installation: {[p.name for p in ordered_pkg_files]}",
                    section="download",
                )
            else:
                glog.log("The LLM did not return any valid download link for this version.")
                finish_status = "NO LINKS"
                await safe_edit(status_msg, "❌ No download link could be extracted for this version.")
                return

        # Adds already downloaded items to completed history
        for already_item in already_downloaded_items:
            completed_items.append(already_item)

        if download_queue:
            # Sorts by server priority (Akirabox first, 1fichier last)
            download_queue.sort(key=lambda item: _server_priority(item[1]))

            # Remove duplicate URLs (LLM and page extraction often return
            # the same mirror; before the same file was downloaded several times).
            deduped_queue = []
            seen_queue_urls: set[str] = set()
            for item_name, url in download_queue:
                key = url.rstrip("/")
                if key in seen_queue_urls:
                    glog.log(f"Duplicate mirror ignored: {url}", section="download")
                    continue
                seen_queue_urls.add(key)
                deduped_queue.append((item_name, url))
            download_queue = deduped_queue

            # Akirabox folders contain multiple files (/file). Expand each one into
            # separate items; treating them as a single link resulted in 404.
            expanded_queue = []
            for item_name, raw_url in download_queue:
                if "akirabox" in raw_url.lower() and "/folder" in raw_url.lower():
                    glog.log(f"Expanding Akirabox folder: {raw_url}", section="download")
                    try:
                        folder_files = await resolver.resolve_akirabox_folder(raw_url)
                    except Exception as exc:
                        glog.log(
                            f"Failed to expand Akirabox folder {raw_url}: {exc}",
                            section="download", level="WARNING",
                        )
                        expanded_queue.append((item_name, raw_url))
                    else:
                        for file_idx, file_url in enumerate(folder_files, start=1):
                            expanded_queue.append((f"{item_name}.{file_idx}", file_url))
                else:
                    expanded_queue.append((item_name, raw_url))
            download_queue = expanded_queue

            glog.section("4. Link resolution and downloads")
            glog.log_json(
                "Download queue",
                [{"item": item_name, "url": url} for item_name, url in download_queue],
            )
            glog.log(f"Destination folder: {game_dir}")

            # Shows the download queue in the Telegram message
            # Only displays "Starting resolution..." if there are items to download
            if download_queue:
                summary_text += "\n⏳ Starting link resolution and download...\n\n📋 **Download Queue:**\n"
                for item_name, url in download_queue:
                    server = _server_name(url)
                    summary_text += f"• {md_escape(f'{item_name} [{server}]')}\n"
                await safe_edit(status_msg, summary_text, parse_mode="Markdown")

        # 4. Processes each file in the queue
        for item_name, raw_url in download_queue:
            # If a previous download was cancelled, stop the entire queue
            if job.cancelled:
                download_cancelled = True
            if download_cancelled:
                break

            server = _server_name(raw_url)
            glog.log(f"Processing item: {item_name} [{server}]", section="download")
            glog.log(f"Original URL: {raw_url}", section="download")

            # History of already completed items
            history = ""
            if completed_items:
                history = "\n".join(f"✓ Completed: {md_escape(c)}" for c in completed_items) + "\n\n"

            # Cancellation event for this download
            cancel_event = asyncio.Event()
            active_downloads[user.id] = cancel_event
            cancel_markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Cancel download", callback_data=f"cancel_download_{user.id}")]]
            )

            # Callback to update progress in Telegram
            async def on_progress(percent, speed, eta, downloaded, total, tool_name="aria2c"):
                text = (
                    f"{summary_text}\n\n"
                    f"{history}"
                    f"⬇️ **Downloading {md_escape(item_name)}** [{server}] ({tool_name}):\n"
                    f"📊 Progress: `{percent}%` ({downloaded} / {total})\n"
                    f"⚡ Speed: `{speed}` | Remaining: `{eta}`"
                )
                await safe_edit(status_msg, text, parse_mode="Markdown", reply_markup=cancel_markup)

            downloaded_path = None
            download_error = None
            try:
                downloaded_path = await item_downloader.download_item(
                    raw_url,
                    game_dir,
                    item_name=item_name,
                    password=parsed.archive_password,
                    progress_callback=on_progress,
                    cancel_event=cancel_event,
                    fallback_urls=parsed.mirrors_for(raw_url),
                )
            except item_downloader.ItemDownloadError as e:
                download_error = str(e)
                glog.log(f"Download failure of {item_name}: {e}", section="download", level="ERROR")
                if "cancelado" in download_error.lower():
                    download_cancelled = True
                    glog.log("Download cancelled by user; stopping queue.", section="download")
            finally:
                active_downloads.pop(user.id, None)

            if download_cancelled:
                break

            if download_error is not None:
                failed_items.append(f"{item_name} ({download_error})")
                continue

            size_mb = downloaded_path.stat().st_size / (2**20) if downloaded_path.exists() else 0
            glog.log(f"Download completed: {downloaded_path} ({size_mb:.1f} MB)", section="download")
            real_name = downloaded_path.stem if downloaded_path else item_name
            completed_items.append(f"{item_name} - {real_name} [{server}]")

            # Remove remaining .unfinished files from 1fichier-dl after success
            for unfinished in game_dir.glob("*.unfinished"):
                try:
                    unfinished.unlink()
                    glog.log(f".unfinished file removed: {unfinished.name}", section="download")
                except Exception:
                    pass

            # Extraction and cleanup of RARs if necessary
            await safe_edit(
                status_msg,
                f"{summary_text}\n\n{history}📦 Processing/extracting **{md_escape(item_name)}** [{server}]...",
                parse_mode="Markdown"
            )
            pkgs = await extractor.extract_and_cleanup(downloaded_path, parsed.archive_password)
            ordered_pkg_files.extend(pkgs)
            glog.log(f"PKGs ready ({item_name}): {[p.name for p in pkgs]}", section="extraction")

        # Report items that failed
        if failed_items:
            glog.log(f"Failed items: {failed_items}", section="download", level="WARN")

        if not ordered_pkg_files:
            glog.log("No file could be downloaded.", section="download", level="ERROR")
            failed_detail = "\n".join(f"• {md_escape(item)}" for item in failed_items)
            await safe_edit(
                status_msg,
                f"{summary_text}\n\n❌ **It was not possible to download any file.**\n"
                f"Reasons:\n{failed_detail}\n\n"
                "Try again later or choose another game.",
                parse_mode="Markdown"
            )
            finish_status = "DOWNLOAD_FAILED"
            return

        # If download was cancelled by user, do not proceed to installation
        if download_cancelled:
            glog.log("Download cancelled by user; PS4 installation ignored.", section="download")
            await safe_edit(
                status_msg,
                f"{summary_text}\n\n⏹️ **Download cancelled by user.**\n\n"
                "The process was interrupted. You can try again with another game.",
                parse_mode="Markdown",
            )
            finish_status = "USER_CANCELLED"
            return

        failed_note = f"\n⚠️ Failed: {len(failed_items)} item(s)." if failed_items else ""

        # 5. Installation on PS4
        glog.section("5. Installation on PS4")

        ps4_online = ps4_installer.is_ps4_online()
        glog.log(f"PS4 online: {ps4_online}")

        if not ps4_online:
            glog.log("PS4 offline. Installation pending; packages ready on HDD.", section="ps4")
            pending_installations[user.id] = {
                "pkgs": ordered_pkg_files,
                "game_title": parsed.title,
                "log_path": str(glog.filepath),
            }
            keyboard = [[InlineKeyboardButton("🎮 I already turned on the PS4, install now!", callback_data=f"install_{user.id}")]]
            reply_markup = InlineKeyboardMarkup(keyboard)
            finish_status = "WAITING_FOR_PS4"
            await safe_edit(
                status_msg,
                f"{summary_text}\n\n"
                f"⚠️ **The PS4 ({config.PS4_IP}) is turned off or inaccessible at the moment.**\n\n"
                f"The `.pkg` files are saved and ready in:\n`{game_dir}`\n\n"
                "Turn on the console and open DirectPackageInstaller/RemotePKGInstaller on PS4, then click the button below to proceed:",
                parse_mode="Markdown",
                reply_markup=reply_markup
            )
            return

        # PS4 is online: notify download complete (msg 2 — generates notification)
        # and remove the status message (msg 1) so the chat stays clean.
        await notify(
            context,
            update.effective_chat.id,
            f"✅ Download de *{md_escape(parsed.title)}* concluído.{failed_note}",
        )
        try:
            await status_msg.delete()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Could not delete status_msg (msg 1): {exc}")

        # Start installation with a fresh progress message (msg 3).
        await run_ps4_installation(
            context,
            update.effective_chat.id,
            ordered_pkg_files,
            parsed.title,
            glog=glog,
            user_id=update.effective_user.id,
        )
        finish_status = "INSTALLATION_TRIGGERED"

    except Exception as e:
        finish_status = "FAILED"
        glog.log_error("bot", e)
        logger.exception("Error during game processing")
        if status_msg:
            await safe_edit(status_msg, f"❌ An error occurred: `{str(e).replace(chr(96), chr(39))}`", parse_mode="Markdown")

    finally:
        glog.finish(status=finish_status, summary=finish_summary)


async def run_ps4_installation(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    pkgs: list[Path],
    game_title: str,
    glog: GameLogger | None = None,
    user_id: Optional[int] = None,
):
    """Sends all PKGs in order to the PS4.

    Creates a fresh progress message (msg 3) for the installation flow and a
    separate completion message (msg 4) when done. Msg 3 is deleted after msg 4
    is sent so the chat stays clean.

    Persists install state (task_id, pkg path, percent) so that, if the bot is
    restarted mid-installation, it can resume tracking from where it left off.
    State is removed when the installation finishes (success or failure).
    """
    if glog:
        glog.section(f"Sending PKGs to PS4: {game_title}")
        glog.log_json("Files to be sent", [str(p) for p in pkgs], section="ps4")

    # Ordena pacotes: jogo base -> update -> DLCs (ordem recomendada para instalação).
    pkgs = ps4_installer.sort_pkgs_for_installation(pkgs)

    # Start DirectPackageInstaller headless once to keep port 8080 open.
    # Quando o Remote PKG Installer está habilitado, o DPI não é necessário:
    # o PS4 baixa o .pkg sozinho via HTTP servido pelo PC.
    if config.PS4_RPI_ENABLED:
        glog and glog.log("Remote PKG Installer enabled; skipping DirectPackageInstaller.", section="ps4")
        dpi_started = True
    else:
        dpi_started = await ps4_installer.start_dpi_headless()
        if dpi_started:
            glog and glog.log("DirectPackageInstaller started headless on port 8080.", section="ps4")
        else:
            glog and glog.log("Could not start DPI headless; port 8080 may not be open.", section="ps4")

    # Cria a mensagem de progresso da instalação (msg 3).
    install_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="🕹️ **Conectando com PS4...**\nAguardando resposta do console...",
        parse_mode="Markdown",
    )

    # Flag para salvar o estado apenas na primeira vez que recebemos o task_id.
    _state_saved = False
    _saved_task_id: Optional[int] = None

    # Callback de progresso de instalação (só usado pelo caminho RPI).
    # Atualiza a mensagem de progresso (msg 3) com porcentagem, bytes e ETA,
    # e persiste o percentual para possível retomada após reinício do bot.
    async def on_install_progress(task_id: int, percent: int, transferred: int, total: int, eta: int) -> None:
        nonlocal _state_saved
        from downloader import format_size, format_eta

        # Salva o estado na primeira vez que recebemos o task_id do PS4,
        # para permitir retomada se o bot reiniciar no meio da instalação.
        if not _state_saved and user_id is not None:
            st = install_state.InstallState(
                task_id=task_id,
                pkg_path=str(pkg_path_atual),
                pkg_name=pkg_name,
                game_title=game_title,
                chat_id=chat_id,
                user_id=user_id,
                percent=percent,
                started_at="",
            )
            install_state.save_state(st)
            _state_saved = True
            _saved_task_id = task_id

        bar_len = 20
        filled = int(bar_len * percent / 100)
        bar = "█" * filled + "░" * (bar_len - filled)
        trans_s = format_size(transferred) if transferred else "0 B"
        total_s = format_size(total) if total else "0 B"
        eta_s = format_eta(eta) if eta else "--"
        text = (
            f"🚀 **Instalando no PS4 ({pkg_idx}/{len(pkgs)}):**\n"
            f"`{pkg_name}`\n\n"
            f"[{bar}] {percent}%\n"
            f"📦 {trans_s} / {total_s}\n"
            f"⏱️ ETA: {eta_s}\n"
            f"🆔 Task: #{task_id}"
        )
        try:
            await safe_edit(install_msg, text, parse_mode="Markdown")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Could not edit install progress message: {e}")

        # Persiste o percentual para retomada após reinício do bot.
        install_state.update_percent(task_id, percent)

    try:
        for idx, pkg in enumerate(pkgs, start=1):
            if glog:
                size_mb = pkg.stat().st_size / (2**20) if pkg.exists() else 0
                glog.log(f"Sending {idx}/{len(pkgs)}: {pkg.name} ({size_mb:.1f} MB)", section="ps4")

            # Captura idx, nome e caminho do pkg no closure do callback.
            pkg_idx = idx
            pkg_name = pkg.name
            pkg_path_atual = str(pkg)

            # Monta a URL HTTP do .pkg (inicia o servidor local se necessário) para
            # poder consultar o PS4 se o pacote já está instalado.
            try:
                pkg_url = ps4_http_server.build_pkg_url(pkg, port=config.RPI_HTTP_PORT)
            except FileNotFoundError as exc:
                if glog:
                    glog.log(f".pkg not found: {exc}", section="ps4")
                await safe_edit(
                    install_msg,
                    f"❌ **The file was not found and was not sent to PS4:**\n`{md_escape(str(exc))}`\n\n"
                    "Delete the file from the game folder and request download again.",
                    parse_mode="Markdown"
                )
                return

            # Verifica se o PKG já está instalado no PS4 antes de enviar.
            already = await ps4_installer.is_pkg_installed_on_ps4(pkg, pkg_url)
            if already is True:
                if glog:
                    glog.log(f"PKG already installed on PS4, skipping: {pkg.name}", section="ps4")
                await safe_edit(
                    install_msg,
                    f"⏭️ **{pkg.name}** já está instalado no PS4, pulando.",
                    parse_mode="Markdown"
                )
                ps4_http_server.stop_http_server()
                await asyncio.sleep(1)
                continue
            elif already is None:
                if glog:
                    glog.log(f"Could not check PS4 install status for {pkg.name}; proceeding anyway.", section="ps4", level="WARNING")

            await safe_edit(
                install_msg,
                f"🚀 **Enviando para PS4 ({idx}/{len(pkgs)}):**\n`{pkg.name}`\n\nAguarde...",
                parse_mode="Markdown"
            )
            try:
                success = await ps4_installer.send_pkg_to_ps4(
                    pkg,
                    progress_callback=on_install_progress if config.PS4_RPI_ENABLED else None,
                )
            except PkgVerificationError as exc:
                if glog:
                    glog.log(f"PKG verification failed: {exc}", section="ps4")
                if _saved_task_id is not None:
                    install_state.remove_state(_saved_task_id)
                await safe_edit(
                    install_msg,
                    f"❌ **The file did not pass verification and was not sent to PS4:**\n`{md_escape(str(exc))}`\n\n"
                    "Delete the file from the game folder and request download again.",
                    parse_mode="Markdown"
                )
                return
            if glog:
                glog.log(f"Send result for {pkg.name}: {'success' if success else 'warning/error'}", section="ps4")
            if not success:
                if _saved_task_id is not None:
                    install_state.remove_state(_saved_task_id)
                await safe_edit(
                    install_msg,
                    f"⚠️ Installer returned a warning when sending `{pkg.name}`. Check the PS4 screen.",
                    parse_mode="Markdown"
                )
                await asyncio.sleep(2)

        if glog:
            glog.log(f"All {len(pkgs)} PKGs were transmitted to the PS4.", section="ps4")

        # Mensagem de conclusão (msg 4).
        complete_msg = await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "🎉 **Instalação concluída!**\n\n"
                f"O jogo **{game_title}** ({len(pkgs)} arquivo(s)) foi instalado no PS4.\n"
                "Acompanhe a conclusão na tela de downloads do console."
            ),
            parse_mode="Markdown",
        )

        # Remove o estado persistido da instalação (já terminou).
        # Tenta obter o último task_id salvo para remover.
        for st in install_state.list_states():
            if st.chat_id == chat_id and st.game_title == game_title:
                install_state.remove_state(st.task_id)
                break

        # Remove a mensagem de progresso (msg 3) após enviar a de conclusão (msg 4).
        try:
            await install_msg.delete()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Could not delete install_msg (msg 3): {exc}")
    finally:
        await ps4_installer.stop_dpi_headless()
        if glog:
            glog.log("DirectPackageInstaller headless stopped.", section="ps4")


async def button_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    data = query.data
    logger.info(f"Callback received: {data} from user {query.from_user.id if query.from_user else 'unknown'}")

    # Cancel download in progress
    if data.startswith("cancel_download_"):
        user_id = int(data.split("_")[2])
        cancel_event = active_downloads.get(user_id)
        logger.info(f"Cancel requested for user {user_id}; event found: {cancel_event is not None}")
        _log_cancel_click(user_id, cancel_event is not None)
        if cancel_event:
            cancel_event.set()
            await query.edit_message_text(
                "⏹️ **Download cancelled by user.**\n\n"
                "The download process was interrupted. You can try again with another game.",
                parse_mode="Markdown"
            )
        else:
            await query.edit_message_text(
                "⚠️ No active download to cancel."
            )
        return

    if data.startswith("install_"):
        user_id = int(data.split("_")[1])
        pending = pending_installations.get(user_id)

        if not pending:
            await query.edit_message_text("No pending installation found.")
            return

        if isinstance(pending, dict):
            pkgs = pending.get("pkgs") or []
            game_title = pending.get("game_title") or "Selected Game"
            log_path = pending.get("log_path")
        else:
            # Compatibility with pending installations in old format (list).
            pkgs = pending
            game_title = "Selected Game"
            log_path = None

        if not pkgs:
            await query.edit_message_text("No pending installation found.")
            return

        user = query.from_user
        user_info = f"{user.full_name} (ID: {user.id})" if user else "Telegram"
        glog = (
            GameLogger.resume(log_path, user_info=user_info)
            if log_path
            else GameLogger(f"installation-{game_title}", user_info=user_info)
        )
        finish_status = "FAILED"

        try:
            glog.log(f"Installation button triggered by {user_info}.", section="callback")
            if not ps4_installer.is_ps4_online():
                glog.log("PS4 still inaccessible; installation not started.", section="callback")
                finish_status = "PS4 OFFLINE"
                await query.edit_message_text(
                    "❌ The PS4 is still inaccessible on the local network. Check if the cable/Wi-Fi is connected and try again."
                )
                return

            await run_ps4_installation(
                context,
                query.message.chat.id,
                pkgs,
                game_title,
                glog=glog,
                user_id=user.id,
            )
            pending_installations.pop(user_id, None)
            finish_status = "INSTALLATION_TRIGGERED"
        except Exception as e:
            glog.log_error("callback-install", e)
            raise
        finally:
            glog.finish(status=finish_status, summary=game_title)


async def post_init(app) -> None:
    """Registers commands in Telegram to appear in the chat "/" menu."""
    try:
        await app.bot.set_my_commands(BOT_COMMANDS)
    except Exception as exc:
        logger.warning(f"Could not register commands in Telegram: {exc}")

    # Recupera instalações que estavam em andamento antes de o bot reiniciar.
    # Se o PS4 ainda estiver respondendo com progresso para algum task_id salvo,
    # notifica o chat correspondente de que a instalação retomou.
    try:
        await _recover_pending_installations(app)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Could not recover pending installations: {exc}")


async def _recover_pending_installations(app) -> None:
    """Tenta retomar instalações RPI que estavam em andamento antes do reinício.

    Para cada estado salvo em disco, consulta o PS4 via /api/get_task_progress.
    Se o console ainda souber da tarefa e ela não completou, envia uma mensagem
    ao chat informando que a instalação foi retomada.
    """
    states = install_state.list_states()
    if not states:
        return

    ps4_online = ps4_installer.is_ps4_online()
    if not ps4_online:
        logger.warning("PS4 is offline; cannot recover pending installations.")
        return

    for st in states:
        try:
            progress = await ps4_rpi_client.get_task_progress(
                config.PS4_IP, st.task_id, port=config.PS4_RPI_PORT
            )
            if not progress or progress.get("status") != "success":
                # O PS4 não conhece mais essa tarefa (app fechou ou console reiniciou).
                install_state.remove_state(st.task_id)
                continue

            percent = progress.get("progress_percent", 0)
            if percent >= 100:
                # Já terminou, remove o estado.
                install_state.remove_state(st.task_id)
                continue

            # Ainda está em andamento: notifica o chat.
            await app.bot.send_message(
                chat_id=st.chat_id,
                text=(
                    f"🔄 **Instalação retomada após reinício do bot**\n\n"
                    f"Jogo: **{st.game_title}**\n"
                    f"Arquivo: `{st.pkg_name}`\n"
                    f"Progresso: **{percent}%**\n"
                    f"Task: #{st.task_id}\n\n"
                    f"Acompanhe abaixo."
                ),
                parse_mode="Markdown",
            )
            logger.info(
                "Recovered pending install: task #%s - %s (%s%%) - chat %s",
                st.task_id, st.pkg_name, percent, st.chat_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Could not recover install state task #{st.task_id}: {exc}")


def main():
    if not config.TELEGRAM_BOT_TOKEN or config.TELEGRAM_BOT_TOKEN == "seu_token_telegram_aqui":
        print("ERROR: TELEGRAM_BOT_TOKEN is not filled in your .env file!")
        print(f"Edit the file {config.BASE_DIR / '.env'} with your credentials.")
        return

    if not config.TELEGRAM_ALLOWED_USERS:
        logger.warning(
            "TELEGRAM_ALLOWED_USERS is empty: anyone who finds the bot "
            "will be able to download and install games. Fill in authorized IDs in .env."
        )

    # concurrent_updates: without this the bot only handles the next message/button when the
    # current download ends, and /queue, /cancel and the cancel button do not work.
    app = ApplicationBuilder().token(config.TELEGRAM_BOT_TOKEN).concurrent_updates(True).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("help", start_command))  # alias de /start
    app.add_handler(CommandHandler("queue", queue_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CallbackQueryHandler(button_callback_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_game_request))

    print("🤖 Telegram bot started successfully! Press Ctrl+C to stop.")
    app.run_polling()


if __name__ == "__main__":
    main()
