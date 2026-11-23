import asyncio
import logging
import re
import shutil
from pathlib import Path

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
import ps4_installer
import resolver
from job_queue import STATUS_RUNNING, Job, JobQueue
from logger_utils import GameLogger
from pkg_verify import PkgVerificationError
from telegram_utils import md_escape, safe_edit

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
# O httpx registra as URLs completas da API do Telegram, incluindo o token do bot.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# Fila ou estado de instalações pendentes aguardando o PS4 ligar
pending_installations = {}

# Eventos de cancelamento de download ativos por user_id
active_downloads: dict[int, asyncio.Event] = {}

# Fila de pedidos: um jogo por vez
job_queue = JobQueue()

# Arquivo de log dedicado para rastrear cliques no botão de cancelar
CANCEL_LOG_FILE = Path(__file__).resolve().parent / "cancel_clicks.log"


def _log_cancel_click(user_id: int, event_found: bool) -> None:
    """Registra no arquivo de cancel_clicks.log cada clique no botão Cancelar."""
    try:
        from datetime import datetime
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{timestamp}] user_id={user_id} event_found={event_found}\n"
        with open(CANCEL_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception as e:
        logger.warning(f"Não foi possível escrever no cancel_clicks.log: {e}")


# Comandos do bot: registrados no Telegram (menu "/") e listados na ajuda.
BOT_COMMANDS = [
    BotCommand("start", "Mostra as instruções"),
    BotCommand("ajuda", "Lista os comandos"),
    BotCommand("status", "Status do PS4 e do disco"),
    BotCommand("fila", "Mostra os pedidos na fila"),
    BotCommand("cancelar", "Cancela seus pedidos"),
    BotCommand("espaco", "Espaço livre em disco"),
    BotCommand("ps4", "Verifica se o PS4 está online"),
]


def commands_help() -> str:
    return "\n".join(f"/{c.command} - {c.description}" for c in BOT_COMMANDS)


def is_user_authorized(user_id: int) -> bool:
    if not config.TELEGRAM_ALLOWED_USERS:
        return True
    return user_id in config.TELEGRAM_ALLOWED_USERS


def item_already_downloaded(item_name: str, pkg_names: list[str]) -> bool:
    """Verifica se já existe um .pkg baixado para este item.

    `pkg_names` são os nomes (em minúsculas) dos .pkg completos da pasta.
    """
    item_lower = item_name.lower()
    # Para "Jogo Base": qualquer .pkg que não contenha "update" ou "dlc"
    if item_lower == "jogo base":
        return any("update" not in n and "dlc" not in n for n in pkg_names)
    # Para updates: .pkg que contenha "update"
    if "update" in item_lower:
        return any("update" in n for n in pkg_names)
    # Para DLCs ("DLC 1", "DLC 2"...): o DLC N só conta como baixado quando já
    # existem pelo menos N .pkg de DLC. Antes, um único .pkg de DLC fazia todos
    # os DLCs da fila serem pulados.
    if "dlc" in item_lower:
        dlc_pkgs = [n for n in pkg_names if "dlc" in n]
        match = re.search(r"(\d+)\s*$", item_lower)
        needed = int(match.group(1)) if match else 1
        return len(dlc_pkgs) >= needed
    return False


async def notify(context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str) -> None:
    """Envia uma mensagem nova (que gera notificação no celular, ao contrário de editar)."""
    try:
        await context.bot.send_message(chat_id=chat_id, text=text, parse_mode="Markdown")
    except Exception as exc:
        logger.warning(f"Não foi possível enviar a notificação: {exc}")


def free_space_gb(path: Path) -> int:
    """Espaço livre, em GB inteiros, no disco onde fica `path` (cria a pasta se preciso)."""
    path.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(path).free // (2**30)


def low_space_message(free_gb: int) -> str:
    return (
        f"💾 **Espaço insuficiente:** restam {free_gb} GB livres em `{config.DOWNLOAD_DIR}` "
        f"e o mínimo configurado é {config.MIN_FREE_SPACE_GB} GB.\n"
        "Libere espaço e envie o pedido novamente."
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_user_authorized(user.id):
        await update.message.reply_text("⛔ Você não tem autorização para usar este bot.")
        return

    msg = (
        f"👋 Olá, {user.first_name}!\n\n"
        "🎮 **PS4 Game Downloader & Installer Bot**\n\n"
        "Basta me enviar o nome de um jogo de PS4 que você deseja baixar (ex: `Bloodborne`).\n\n"
        "🔍 Eu pesquisarei no catálogo do seu site\n"
        f"🧠 Selecionarei a melhor versão com voz/legenda em {md_escape(config.PREFERRED_LANGUAGE)} e servidor Akirabox\n"
        "🔗 Resolverei o link direto via HTTP\n"
        f"⬇️ Baixarei em alta velocidade para `{config.DOWNLOAD_DIR}`\n"
        "📦 Extrairei e removerei os arquivos compactados\n"
        "🚀 E instalarei diretamente no seu PS4 via DirectPackageInstaller!\n\n"
        "Comandos disponíveis:\n"
        f"{commands_help()}"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_user_authorized(user.id):
        return

    # Checa espaço em disco no HDD
    hdd_path = config.DOWNLOAD_DIR
    hdd_path.mkdir(parents=True, exist_ok=True)
    total, used, free = shutil.disk_usage(hdd_path)
    free_gb = free // (2**30)
    total_gb = total // (2**30)

    # Checa PS4
    ps4_online = ps4_installer.is_ps4_online()
    ps4_status = "🟢 Online" if ps4_online else "🔴 Offline"

    msg = (
        "📊 **Status do Sistema:**\n\n"
        f"🕹️ **PS4 ({config.PS4_IP}):** {ps4_status}\n"
        f"💻 **PC Host:** {config.PC_IP}\n"
        f"💾 **Espaço livre em disco:** {free_gb} GB de {total_gb} GB\n"
        f"📁 **Pasta de Download:** `{config.DOWNLOAD_DIR}`\n"
        f"🌐 **Site Catálogo:** `https://dlpsgame.com`"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def space_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_user_authorized(user.id):
        return

    free_gb = free_space_gb(config.DOWNLOAD_DIR)
    total_gb = shutil.disk_usage(config.DOWNLOAD_DIR).total // (2**30)
    enough = "✅" if free_gb >= config.MIN_FREE_SPACE_GB else "⚠️ abaixo do mínimo"
    await update.message.reply_text(
        f"💾 **Espaço em disco:** {free_gb} GB livres de {total_gb} GB {enough}\n"
        f"📁 `{config.DOWNLOAD_DIR}`\n"
        f"Mínimo para novos pedidos: {config.MIN_FREE_SPACE_GB} GB",
        parse_mode="Markdown",
    )


async def ps4_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_user_authorized(user.id):
        return

    online = await asyncio.to_thread(ps4_installer.is_ps4_online)
    status = "🟢 Online" if online else "🔴 Offline ou inacessível"
    await update.message.reply_text(f"🕹️ **PS4 ({config.PS4_IP or 'IP não configurado'}):** {status}", parse_mode="Markdown")


async def queue_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_user_authorized(user.id):
        return

    jobs = job_queue.jobs()
    if not jobs:
        await update.message.reply_text("📭 A fila está vazia.")
        return

    lines = ["📋 **Fila de pedidos:**\n"]
    waiting_number = 0
    for job in jobs:
        owner = " (seu)" if job.user_id == user.id else ""
        if job.status == STATUS_RUNNING:
            lines.append(f"▶️ {md_escape(job.query)}{owner} — em andamento")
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
        await update.message.reply_text("ℹ️ Você não tem pedidos em andamento nem na fila.")
        return

    # Interrompe o download que estiver rodando agora (se já tiver começado)
    event = active_downloads.get(user.id)
    if event:
        event.set()

    parts = []
    if result.running_cancelled:
        parts.append("o pedido em andamento foi interrompido")
    if result.waiting_removed:
        parts.append(f"{result.waiting_removed} pedido(s) saíram da fila")
    await update.message.reply_text("⏹️ " + " e ".join(parts).capitalize() + ".")


async def handle_game_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Entrada dos pedidos de jogo: coloca na fila e processa um por vez."""
    user = update.effective_user
    if not is_user_authorized(user.id):
        await update.message.reply_text("⛔ Você não tem autorização para usar este bot.")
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
            f"⏳ `{query}` entrou na fila (posição {ahead}). Use /fila para acompanhar "
            "ou /cancelar para desistir.",
            parse_mode="Markdown",
        )

    if not await job_queue.acquire(job):
        await update.message.reply_text(f"🗑️ `{query}` foi removido da fila.", parse_mode="Markdown")
        return
    try:
        # Na espera, o pedido da frente pode ter ocupado o disco: confere de novo.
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
    finish_status = "EM ANDAMENTO"
    finish_summary = None
    status_msg = None

    glog.log(f"Solicitação recebida de {user_info}: '{query}'")

    try:
        status_msg = await update.message.reply_text(
            f"🔍 Pesquisando `{query}` no catálogo...", parse_mode="Markdown"
        )

        # 1. Pesquisa jogos
        glog.section("1. Busca no catálogo")
        results = await catalog.search_games(query, limit=3)
        if not results:
            glog.log(f"Nenhum jogo encontrado para '{query}'.")
            finish_status = "SEM RESULTADOS"
            await safe_edit(status_msg, f"❌ Nenhum jogo encontrado para a busca: `{query}`.", parse_mode="Markdown")
            return

        glog.log_json("Resultados encontrados", results)
        titles_found = "\n".join(f"• {r['title']}" for r in results)
        await safe_edit(
            status_msg,
            f"🔍 **{len(results)} candidatos encontrados:**\n{titles_found}\n\n🧠 Comparando edições, idiomas e patches com a LLM...",
            parse_mode="Markdown"
        )

        # 2. Obtém conteúdo das páginas candidatas em paralelo
        glog.section("2. Carregamento das páginas candidatas")
        candidate_pages = await asyncio.gather(*[catalog.get_game_page_content(r["url"]) for r in results])
        for page in candidate_pages:
            glog.log(
                f"Página carregada: {page['title']} ({page['url']}) - "
                f"{len(page.get('raw_html', ''))} caracteres de HTML"
            )

        # 3. LLM analisa e compara as páginas para selecionar a melhor versão
        glog.section("3. Análise e escolha da versão pela LLM")
        parsed = llm_parser.parse_game_candidates(candidate_pages, query)
        glog.log_json("Versão vencedora retornada pela LLM", parsed)
        glog.log(f"Resumo: {parsed.title} ({parsed.cusa} - {parsed.region}) | "
                 f"Update: {parsed.update_title or 'nenhum'}")
        finish_summary = f"{parsed.title} ({parsed.cusa})"

        audio_str = md_escape(", ".join(parsed.audio_languages)) if parsed.audio_languages else "Não especificado"
        sub_str = md_escape(", ".join(parsed.subtitle_languages)) if parsed.subtitle_languages else "Não especificado"

        summary_text = (
            f"🎮 **Versão Selecionada:** {md_escape(parsed.title)}\n"
            f"🆔 **CUSA:** `{parsed.cusa}` | **Região:** {md_escape(parsed.region)}\n"
            f"🗣️ **Áudio:** {audio_str}\n"
            f"💬 **Legendas:** {sub_str}\n"
            f"📦 **Update:** {md_escape(parsed.update_title or 'Update Selecionado')}\n"
        )

        await safe_edit(status_msg, summary_text, parse_mode="Markdown")

        if job.cancelled:
            glog.log("Pedido cancelado pelo usuário antes de iniciar os downloads.")
            finish_status = "CANCELADO_USUARIO"
            await safe_edit(status_msg, f"{summary_text}\n\n⏹️ **Pedido cancelado.**", parse_mode="Markdown")
            return

        # Prioridade de servidores para download:
        #   0 = Akirabox (preferido: links diretos estáveis, Turnstile resolvido automaticamente)
        #   50 = Outros servidores diretos (downloadgameps3, vikingfile, etc.)
        #   99 = 1fichier (última opção: limite de velocidade, requer aguardar)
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
            """Aceita apenas URLs http(s) reais; ignora texto sem link ou placeholders."""
            if not url or not isinstance(url, str):
                return False
            u = url.strip()
            return u.startswith("http://") or u.startswith("https://")

        def _server_name(url: str) -> str:
            """Retorna o nome amigável do servidor de download a partir da URL."""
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
            return "outro servidor"

        # Diretório exclusivo para este jogo no HDD
        safe_title = "".join(c for c in parsed.title if c.isalnum() or c in (" ", "_", "-")).strip()
        game_dir = config.DOWNLOAD_DIR / safe_title
        game_dir.mkdir(parents=True, exist_ok=True)

        # Verifica quais arquivos já existem na pasta de destino para não baixar novamente
        existing_pkgs = [f for f in game_dir.glob("*.pkg") if f.stat().st_size > 1024]
        # Arquivos .pkg que têm um correspondente .aria2 indicam download interrompido
        # (o aria2c não terminou de gravar). Esses não contam como concluídos.
        # Normaliza os stems removendo ambas as extensões (.aria2 e .pkg) para que
        # a comparação com o stem do .pkg (que já não tem extensão) funcione.
        incomplete_pkg_stems = set()
        for f in game_dir.glob("*.aria2"):
            name = f.name
            if name.endswith(".aria2"):
                name = name[:-len(".aria2")]
            if name.endswith(".pkg"):
                name = name[:-len(".pkg")]
            incomplete_pkg_stems.add(name.lower())

        # Arquivos .unfinished (downloads interrompidos pelo engine do 1fichier-dl)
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

        # Prepara a lista de itens para baixar: (nome, url)
        download_queue = []
        already_downloaded_items: list[str] = []
        if parsed.game_base_url and _is_valid_http_url(parsed.game_base_url):
            if not _already_downloaded("Jogo Base"):
                download_queue.append(("Jogo Base", parsed.game_base_url))
            else:
                glog.log(
                    "Jogo Base já existe na pasta, pulando download.",
                    section="download",
                )
                already_downloaded_items.append("Jogo Base [já baixado]")
        if parsed.update_url and _is_valid_http_url(parsed.update_url):
            update_label = parsed.update_title or "Update"
            if not _already_downloaded(update_label):
                download_queue.append((update_label, parsed.update_url))
            else:
                glog.log(
                    f"{update_label} já existe na pasta, pulando download.",
                    section="download",
                )
                already_downloaded_items.append(f"{update_label} [já baixado]")
        for idx, dlc_url in enumerate(parsed.dlc_urls, start=1):
            if _is_valid_http_url(dlc_url):
                dlc_label = f"DLC {idx}"
                if not _already_downloaded(dlc_label):
                    download_queue.append((dlc_label, dlc_url))
                else:
                    glog.log(
                        f"{dlc_label} já existe na pasta, pulando download.",
                        section="download",
                    )
                    already_downloaded_items.append(f"{dlc_label} [já baixado]")

        ordered_pkg_files = []
        failed_items: list[str] = []
        completed_items: list[str] = []
        download_cancelled = False

        if not download_queue:
            if already_downloaded_items:
                glog.log("Todos os itens já foram baixados anteriormente. Prosseguindo para instalação no PS4.", section="download")
                # Usa os PKGs já existentes na pasta para instalação direta no PS4
                ordered_pkg_files = existing_pkgs[:]
                glog.log(
                    f"PKGs encontrados para instalação: {[p.name for p in ordered_pkg_files]}",
                    section="download",
                )
            else:
                glog.log("A LLM não retornou nenhum link de download válido para esta versão.")
                finish_status = "SEM LINKS"
                await safe_edit(status_msg, "❌ Nenhum link de download pôde ser extraído para esta versão.")
                return

        # Adiciona itens já baixados ao histórico de concluídos
        for already_item in already_downloaded_items:
            completed_items.append(already_item)

        if download_queue:
            # Ordena por prioridade de servidor (Akirabox primeiro, 1file por último)
            download_queue.sort(key=lambda item: _server_priority(item[1]))

            # Remove URLs duplicadas (a LLM e a extração da página costumam retornar
            # o mesmo espelho; antes o mesmo arquivo era baixado várias vezes).
            deduped_queue = []
            seen_queue_urls: set[str] = set()
            for item_name, url in download_queue:
                key = url.rstrip("/")
                if key in seen_queue_urls:
                    glog.log(f"Espelho duplicado ignorado: {url}", section="download")
                    continue
                seen_queue_urls.add(key)
                deduped_queue.append((item_name, url))
            download_queue = deduped_queue

            # Pastas do Akirabox contêm vários arquivos (/file). Expande cada uma em
            # itens separados; tratá-las como um único link resultava em 404.
            expanded_queue = []
            for item_name, raw_url in download_queue:
                if "akirabox" in raw_url.lower() and "/folder" in raw_url.lower():
                    glog.log(f"Expandindo pasta Akirabox: {raw_url}", section="download")
                    try:
                        folder_files = await resolver.resolve_akirabox_folder(raw_url)
                    except Exception as exc:
                        glog.log(
                            f"Falha ao expandir pasta Akirabox {raw_url}: {exc}",
                            section="download", level="WARNING",
                        )
                        expanded_queue.append((item_name, raw_url))
                    else:
                        for file_idx, file_url in enumerate(folder_files, start=1):
                            expanded_queue.append((f"{item_name}.{file_idx}", file_url))
                else:
                    expanded_queue.append((item_name, raw_url))
            download_queue = expanded_queue

            glog.section("4. Resolução de links e downloads")
            glog.log_json(
                "Fila de downloads",
                [{"item": item_name, "url": url} for item_name, url in download_queue],
            )
            glog.log(f"Pasta de destino: {game_dir}")

            # Mostra a fila de download na mensagem do Telegram
            # Só exibe "Iniciando resolução..." se houver itens para baixar
            if download_queue:
                summary_text += "\n⏳ Iniciando resolução de links e download...\n\n📋 **Fila de Download:**\n"
                for item_name, url in download_queue:
                    server = _server_name(url)
                    summary_text += f"• {md_escape(f'{item_name} [{server}]')}\n"
                await safe_edit(status_msg, summary_text, parse_mode="Markdown")

        # 4. Processa cada arquivo da fila
        for item_name, raw_url in download_queue:
            # Se um download anterior foi cancelado, para a fila inteira
            if job.cancelled:
                download_cancelled = True
            if download_cancelled:
                break

            server = _server_name(raw_url)
            glog.log(f"Processando item: {item_name} [{server}]", section="download")
            glog.log(f"URL original: {raw_url}", section="download")

            # Histórico de itens já concluídos
            history = ""
            if completed_items:
                history = "\n".join(f"✓ Concluído: {md_escape(c)}" for c in completed_items) + "\n\n"

            # Evento de cancelamento para este download
            cancel_event = asyncio.Event()
            active_downloads[user.id] = cancel_event
            cancel_markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Cancelar download", callback_data=f"cancel_download_{user.id}")]]
            )

            # Callback de atualização do progresso no Telegram
            async def on_progress(percent, speed, eta, downloaded, total, tool_name="aria2c"):
                text = (
                    f"{summary_text}\n\n"
                    f"{history}"
                    f"⬇️ **Baixando {md_escape(item_name)}** [{server}] ({tool_name}):\n"
                    f"📊 Progresso: `{percent}%` ({downloaded} / {total})\n"
                    f"⚡ Velocidade: `{speed}` | ⏳ Restante: `{eta}`"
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
                )
            except item_downloader.ItemDownloadError as e:
                download_error = str(e)
                glog.log(f"Falha no download de {item_name}: {e}", section="download", level="ERROR")
                if "cancelado" in download_error.lower():
                    download_cancelled = True
                    glog.log("Download cancelado pelo usuário; parando a fila.", section="download")
            finally:
                active_downloads.pop(user.id, None)

            if download_cancelled:
                break

            if download_error is not None:
                failed_items.append(f"{item_name} ({download_error})")
                continue

            size_mb = downloaded_path.stat().st_size / (2**20) if downloaded_path.exists() else 0
            glog.log(f"Download concluído: {downloaded_path} ({size_mb:.1f} MB)", section="download")
            real_name = downloaded_path.stem if downloaded_path else item_name
            completed_items.append(f"{item_name} - {real_name} [{server}]")

            # Limpa arquivos .unfinished restantes do 1fichier-dl após sucesso
            for unfinished in game_dir.glob("*.unfinished"):
                try:
                    unfinished.unlink()
                    glog.log(f"Arquivo .unfinished removido: {unfinished.name}", section="download")
                except Exception:
                    pass

            # Extração e limpeza de RARs se necessário
            await safe_edit(
                status_msg,
                f"{summary_text}\n\n{history}📦 Processando/extraindo **{md_escape(item_name)}** [{server}]...",
                parse_mode="Markdown"
            )
            pkgs = await extractor.extract_and_cleanup(downloaded_path, parsed.archive_password)
            ordered_pkg_files.extend(pkgs)
            glog.log(f"PKGs prontos ({item_name}): {[p.name for p in pkgs]}", section="extração")

        # Relatório de itens que falharam
        if failed_items:
            glog.log(f"Itens que falharam: {failed_items}", section="download", level="WARN")

        if not ordered_pkg_files:
            glog.log("Nenhum arquivo pôde ser baixado.", section="download", level="ERROR")
            failed_detail = "\n".join(f"• {md_escape(item)}" for item in failed_items)
            await safe_edit(
                status_msg,
                f"{summary_text}\n\n❌ **Não foi possível baixar nenhum arquivo.**\n"
                f"Motivos:\n{failed_detail}\n\n"
                "Tente novamente mais tarde ou escolha outro jogo.",
                parse_mode="Markdown"
            )
            finish_status = "FALHOU_DOWNLOAD"
            return

        # Se o download foi cancelado pelo usuário, não prossegue para instalação
        if download_cancelled:
            glog.log("Download cancelado pelo usuário; instalação no PS4 ignorada.", section="download")
            await safe_edit(
                status_msg,
                f"{summary_text}\n\n⏹️ **Download cancelado pelo usuário.**\n\n"
                "O processo foi interrompido. Você pode tentar novamente com outro jogo.",
                parse_mode="Markdown",
            )
            finish_status = "CANCELADO_USUARIO"
            return

        failed_note = f"\n⚠️ Falharam: {len(failed_items)} item(ns)." if failed_items else ""
        await notify(
            context,
            update.effective_chat.id,
            f"✅ Download de *{md_escape(parsed.title)}* finalizado.{failed_note}",
        )

        # 5. Instalação no PS4
        glog.section("5. Instalação no PS4")
        await safe_edit(
            status_msg,
            f"{summary_text}\n\n✅ Todos os arquivos foram baixados e extraídos!\n🕹️ Verificando conexão com o PS4...",
            parse_mode="Markdown"
        )

        ps4_online = ps4_installer.is_ps4_online()
        glog.log(f"PS4 online: {ps4_online}")

        if not ps4_online:
            glog.log("PS4 offline. Instalação pendente; pacotes prontos no HDD.", section="ps4")
            pending_installations[user.id] = {
                "pkgs": ordered_pkg_files,
                "game_title": parsed.title,
                "log_path": str(glog.filepath),
            }
            keyboard = [[InlineKeyboardButton("🎮 Já liguei o PS4, instalar agora!", callback_data=f"install_{user.id}")]]
            reply_markup = InlineKeyboardMarkup(keyboard)
            finish_status = "AGUARDANDO PS4"
            await safe_edit(
                status_msg,
                f"{summary_text}\n\n"
                f"⚠️ **O PS4 ({config.PS4_IP}) está desligado ou inacessível no momento.**\n\n"
                f"Os arquivos `.pkg` estão salvos e prontos em:\n`{game_dir}`\n\n"
                "Ligue o console e abra o DirectPackageInstaller/RemotePKGInstaller no PS4, depois clique no botão abaixo para prosseguir:",
                parse_mode="Markdown",
                reply_markup=reply_markup
            )
            return

        # Se o PS4 já estiver ligado, inicia o envio
        await run_ps4_installation(status_msg, ordered_pkg_files, parsed.title, glog=glog)
        finish_status = "INSTALAÇÃO DISPARADA"

    except Exception as e:
        finish_status = "FALHOU"
        glog.log_error("bot", e)
        logger.exception("Erro durante processamento do jogo")
        if status_msg:
            await safe_edit(status_msg, f"❌ Ocorreu um erro: `{str(e).replace(chr(96), chr(39))}`", parse_mode="Markdown")

    finally:
        glog.finish(status=finish_status, summary=finish_summary)


async def run_ps4_installation(
    status_msg,
    pkgs: list[Path],
    game_title: str,
    glog: GameLogger | None = None,
):
    """Envia todos os PKGs em ordem para o PS4."""
    if glog:
        glog.section(f"Envio dos PKGs para o PS4: {game_title}")
        glog.log_json("Arquivos que serão enviados", [str(p) for p in pkgs], section="ps4")

    for idx, pkg in enumerate(pkgs, start=1):
        if glog:
            size_mb = pkg.stat().st_size / (2**20) if pkg.exists() else 0
            glog.log(f"Enviando {idx}/{len(pkgs)}: {pkg.name} ({size_mb:.1f} MB)", section="ps4")

        await safe_edit(
            status_msg,
            f"🚀 **Enviando para o PS4 ({idx}/{len(pkgs)}):**\n`{pkg.name}`\n\nAguarde...",
            parse_mode="Markdown"
        )
        try:
            success = await ps4_installer.send_pkg_to_ps4(pkg)
        except PkgVerificationError as exc:
            if glog:
                glog.log(f"Verificação do .pkg falhou: {exc}", section="ps4")
            await safe_edit(
                status_msg,
                f"❌ **O arquivo não passou na verificação e não foi enviado ao PS4:**\n`{md_escape(str(exc))}`\n\n"
                "Apague o arquivo da pasta do jogo e peça o download novamente.",
                parse_mode="Markdown"
            )
            return
        if glog:
            glog.log(f"Resultado do envio de {pkg.name}: {'sucesso' if success else 'aviso/erro'}", section="ps4")
        if not success:
            await safe_edit(
                status_msg,
                f"⚠️ O DirectPackageInstaller retornou um aviso ao enviar `{pkg.name}`. Verifique a tela do PS4.",
                parse_mode="Markdown"
            )
            await asyncio.sleep(2)

    if glog:
        glog.log(f"Todos os {len(pkgs)} PKGs foram transmitidos para o PS4.", section="ps4")

    await safe_edit(
        status_msg,
        "🎉 **Instalação disparada com sucesso!**\n\n"
        f"O jogo **{game_title}** ({len(pkgs)} arquivos) foi transmitido para o PS4.\n"
        "Acompanhe o término da instalação na tela de downloads do console.",
        parse_mode="Markdown"
    )


async def button_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    data = query.data
    logger.info(f"Callback recebido: {data} de user {query.from_user.id if query.from_user else 'desconhecido'}")

    # Cancelar download em andamento
    if data.startswith("cancel_download_"):
        user_id = int(data.split("_")[2])
        cancel_event = active_downloads.get(user_id)
        logger.info(f"Cancel requested for user {user_id}; event found: {cancel_event is not None}")
        _log_cancel_click(user_id, cancel_event is not None)
        if cancel_event:
            cancel_event.set()
            await query.edit_message_text(
                "⏹️ **Download cancelado pelo usuário.**\n\n"
                "O processo de download foi interrompido. Você pode tentar novamente com outro jogo.",
                parse_mode="Markdown"
            )
        else:
            await query.edit_message_text(
                "⚠️ Nenhum download ativo para cancelar."
            )
        return

    if data.startswith("install_"):
        user_id = int(data.split("_")[1])
        pending = pending_installations.get(user_id)

        if not pending:
            await query.edit_message_text("Nenhuma instalação pendente encontrada.")
            return

        if isinstance(pending, dict):
            pkgs = pending.get("pkgs") or []
            game_title = pending.get("game_title") or "Jogo Selecionado"
            log_path = pending.get("log_path")
        else:
            # Compatibilidade com instalações pendentes no formato antigo (lista).
            pkgs = pending
            game_title = "Jogo Selecionado"
            log_path = None

        if not pkgs:
            await query.edit_message_text("Nenhuma instalação pendente encontrada.")
            return

        user = query.from_user
        user_info = f"{user.full_name} (ID: {user.id})" if user else "Telegram"
        glog = (
            GameLogger.resume(log_path, user_info=user_info)
            if log_path
            else GameLogger(f"instalacao-{game_title}", user_info=user_info)
        )
        finish_status = "FALHOU"

        try:
            glog.log(f"Botão de instalação acionado por {user_info}.", section="callback")
            if not ps4_installer.is_ps4_online():
                glog.log("PS4 continua inacessível; instalação não iniciada.", section="callback")
                finish_status = "PS4 OFFLINE"
                await query.edit_message_text(
                    "❌ O PS4 continua inacessível na rede local. Verifique se o cabo/Wi-Fi está conectado e tente novamente."
                )
                return

            await run_ps4_installation(query.message, pkgs, game_title, glog=glog)
            pending_installations.pop(user_id, None)
            finish_status = "INSTALAÇÃO DISPARADA"
        except Exception as e:
            glog.log_error("callback-install", e)
            raise
        finally:
            glog.finish(status=finish_status, summary=game_title)


async def post_init(app) -> None:
    """Registra os comandos no Telegram para aparecerem no menu "/" do chat."""
    try:
        await app.bot.set_my_commands(BOT_COMMANDS)
    except Exception as exc:
        logger.warning(f"Não foi possível registrar os comandos no Telegram: {exc}")


def main():
    if not config.TELEGRAM_BOT_TOKEN or config.TELEGRAM_BOT_TOKEN == "seu_token_telegram_aqui":
        print("ERRO: TELEGRAM_BOT_TOKEN não está preenchido no seu arquivo .env!")
        print(f"Edite o arquivo {config.BASE_DIR / '.env'} com suas credenciais.")
        return

    if not config.TELEGRAM_ALLOWED_USERS:
        logger.warning(
            "TELEGRAM_ALLOWED_USERS está vazio: qualquer pessoa que encontrar o bot "
            "poderá baixar e instalar jogos. Preencha os IDs autorizados no .env."
        )

    # concurrent_updates: sem isso o bot só trata a próxima mensagem/botão quando o
    # download atual termina, e /fila, /cancelar e o botão de cancelar não funcionam.
    app = ApplicationBuilder().token(config.TELEGRAM_BOT_TOKEN).concurrent_updates(True).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("help", start_command))
    app.add_handler(CommandHandler("ajuda", start_command))
    app.add_handler(CommandHandler("fila", queue_command))
    app.add_handler(CommandHandler("cancelar", cancel_command))
    app.add_handler(CommandHandler("espaco", space_command))
    app.add_handler(CommandHandler("ps4", ps4_command))
    app.add_handler(CallbackQueryHandler(button_callback_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_game_request))

    print("🤖 Bot Telegram iniciado com sucesso! Pressione Ctrl+C para parar.")
    app.run_polling()


if __name__ == "__main__":
    main()
