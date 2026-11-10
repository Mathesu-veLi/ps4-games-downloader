import asyncio
import os
import shutil
import logging
from pathlib import Path
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

import config
import catalog
import llm_parser
import resolver
import downloader
import extractor
import fichier_downloader
import ps4_installer
from logger_utils import GameLogger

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


def is_user_authorized(user_id: int) -> bool:
    if not config.TELEGRAM_ALLOWED_USERS:
        return True
    return user_id in config.TELEGRAM_ALLOWED_USERS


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
        "🧠 Selecionarei a melhor versão com voz/legenda em português e servidor Akirabox\n"
        "🔗 Resolverei o link direto no Zen Browser (Kitsune)\n"
        "⬇️ Baixarei em alta velocidade para o `/mnt/HDD`\n"
        "📦 Extrairei e removerei os arquivos compactados\n"
        "🚀 E instalarei diretamente no seu PS4 via DirectPackageInstaller!\n\n"
        "Comandos disponíveis:\n"
        "/status - Verifica conexão com o PS4, Zen Browser e espaço no HDD\n"
        "/help - Ajuda e instruções"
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
        f"💾 **Espaço Livre no HDD:** {free_gb} GB de {total_gb} GB\n"
        f"📁 **Pasta de Download:** `{config.DOWNLOAD_DIR}`\n"
        f"🌐 **Site Catálogo:** `{config.SITE_BASE_URL}`"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def handle_game_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_user_authorized(user.id):
        await update.message.reply_text("⛔ Você não tem autorização para usar este bot.")
        return

    query = update.message.text.strip()
    if not query:
        return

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
            await status_msg.edit_text(f"❌ Nenhum jogo encontrado para a busca: `{query}`.", parse_mode="Markdown")
            return

        glog.log_json("Resultados encontrados", results)
        titles_found = "\n".join(f"• {r['title']}" for r in results)
        await status_msg.edit_text(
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

        audio_str = ", ".join(parsed.audio_languages) if parsed.audio_languages else "Não especificado"
        sub_str = ", ".join(parsed.subtitle_languages) if parsed.subtitle_languages else "Não especificado"

        summary_text = (
            f"🎮 **Versão Selecionada:** {parsed.title}\n"
            f"🆔 **CUSA:** `{parsed.cusa}` | **Região:** {parsed.region}\n"
            f"🗣️ **Áudio:** {audio_str}\n"
            f"💬 **Legendas:** {sub_str}\n"
            f"📦 **Update:** {parsed.update_title or 'Update Selecionado'}\n"
        )

        # Só explica motivo do update se for uma versão modificada/customizada.
        if parsed.reason_for_update_choice:
            summary_text += (
                f"🎯 **Motivo do Update:** {parsed.reason_for_update_choice}\n"
            )

        await status_msg.edit_text(summary_text, parse_mode="Markdown")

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

        def _is_permanent_download_error(error_msg: str) -> bool:
            """Erros que não adianta repetir no mesmo link (senha, link morto)."""
            message = error_msg.lower()
            return any(
                marker in message
                for marker in (
                    "senha", "password", "incorrectpassword",
                    "link indisponível", "link unavailable", "file not found",
                )
            )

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

        def _extrair_links_da_pagina(candidate_pages: list[dict]) -> list[tuple[str, str]]:
            """
            Extrai links de download de TODOS os servidores da página bruta (raw_html),
            não apenas os que a LLM retornou. Serve como fallback quando o Akirabox falha.
            Retorna lista de (nome_item, url).
            """
            import re as _re

            # Apenas hosts de arquivo direto. Páginas agregadoras do
            # downloadgameps3 (inclusive /guide-*) e posts relacionados não
            # entram na fila: antes elas geravam downloads de outros jogos.
            DOWNLOAD_DOMAINS = (
                "mediafire.com", "1fichier.com", "vikingfile.com",
                "mega.nz", "uptobox.com", "akirabox.com", "akirabox.to",
            )

            links_existentes = set()
            links_extra: list[tuple[str, str]] = []

            # Procura em todas as páginas candidatas pelo raw_html
            for page in candidate_pages:
                raw_html = page.get("raw_html", "") or ""
                # Encontra todos os links http(s) dos domínios de download conhecidos
                for match in _re.finditer(
                    r'https?://(?:www\.)?(?:mediafire|1fichier|vikingfile|akirabox|mega\.nz|uptobox)\.[A-Za-z0-9./?=&_%:-]+',
                    raw_html,
                ):
                    url = match.group(0).rstrip(").,;\"'")
                    # Entidades HTML (&amp;) quebram o link se forem para o aria2c.
                    url = url.replace("&amp;", "&").replace("&amp", "&")
                    if url not in links_existentes:
                        links_existentes.add(url)
                        server = _server_name(url)
                        links_extra.append((f"Espelho [{server}]", url))

            return links_extra

        # Diretório exclusivo para este jogo no HDD
        safe_title = "".join(c for c in parsed.title if c.isalnum() or c in (" ", "_", "-")).strip()
        game_dir = config.DOWNLOAD_DIR / safe_title
        game_dir.mkdir(parents=True, exist_ok=True)

        # Verifica quais arquivos já existem na pasta de destino para não baixar novamente
        existing_pkgs = [
            f for f in game_dir.glob("*.pkg")
            if not f.name.endswith(".aria2") and f.stat().st_size > 1024
        ]
        # Arquivos .pkg que têm um correspondente .aria2 indicam download interrompido
        # (o aria2c não terminou de gravar). Esses não contam como concluídos.
        incomplete_pkg_stems = {
            f.stem for f in game_dir.glob("*.aria2")
        }
        # Arquivos .unfinished (downloads interrompidos pelo engine do 1fichier-dl)
        unfinished_files = {
            f.stem for f in game_dir.glob("*.unfinished")
        }
        existing_pkg_names = [
            f.name.lower() for f in existing_pkgs
            if f.stem not in incomplete_pkg_stems and f.stem not in unfinished_files
        ]

        def _already_downloaded(item_name: str) -> bool:
            """Verifica se já existe um .pkg baixado para este item.

            Retorna False se houver sinais de download interrompido (.aria2 ou .unfinished)
            para forçar o re-download do item.
            """
            item_lower = item_name.lower()
            for pkg_name in existing_pkg_names:
                # Para "Jogo Base": qualquer .pkg que não contenha "update" ou "dlc"
                if item_lower == "jogo base":
                    if "update" not in pkg_name and "dlc" not in pkg_name:
                        return True
                # Para updates: .pkg que contenha "update"
                elif "update" in item_lower:
                    if "update" in pkg_name:
                        return True
                # Para DLCs: .pkg que contenha "dlc"
                elif "dlc" in item_lower:
                    if "dlc" in pkg_name:
                        return True
            return False

        # Prepara a lista de itens para baixar: (nome, url)
        download_queue = []
        already_downloaded_items: list[str] = []
        if parsed.game_base_url and _is_valid_http_url(parsed.game_base_url):
            if not _already_downloaded("Jogo Base"):
                download_queue.append(("Jogo Base", parsed.game_base_url))
            else:
                glog.log(
                    f"Jogo Base já existe na pasta, pulando download.",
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

        if not download_queue:
            glog.log("A LLM não retornou nenhum link de download válido para esta versão.")
            finish_status = "SEM LINKS"
            await status_msg.edit_text("❌ Nenhum link de download pôde ser extraído para esta versão.")
            return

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
                summary_text += f"• {item_name} [{server}]\n"
            await status_msg.edit_text(summary_text, parse_mode="Markdown")

        ordered_pkg_files = []
        failed_items: list[str] = []
        completed_items: list[str] = []

        # Adiciona itens já baixados ao histórico de concluídos
        for already_item in already_downloaded_items:
            completed_items.append(already_item)

        # 4. Processa cada arquivo da fila
        for item_name, raw_url in download_queue:
            server = _server_name(raw_url)
            glog.log(f"Processando item: {item_name} [{server}]", section="download")
            glog.log(f"URL original: {raw_url}", section="download")

            # Histórico de itens já concluídos
            history = ""
            if completed_items:
                history = "\n".join(f"✓ Concluído: {c}" for c in completed_items) + "\n\n"

            # Evento de cancelamento para este download
            cancel_event = asyncio.Event()
            active_downloads[user.id] = cancel_event

            # Determina se este item deve usar o engine do 1fichier-dl.
            # Para links 1fichier diretos, decide agora. Para downloadgameps3.net,
            # a decisão é feita após a resolução (o resolver extrai o link 1fichier
            # da página agregadora).
            is_1fichier_direct = "1fichier" in raw_url.lower()
            use_fichier_engine = is_1fichier_direct and config.FICHIER_DL_USE_ENGINE

            # Para servidores Akirabox, tentar até 2 links diferentes,
            # cada um com até 5 tentativas. Para outros servidores, tentar
            # a URL raw diretamente até 5 vezes.
            downloaded_path = None
            download_error = None
            max_link_attempts = 2          # número de links diferentes a tentar
            max_retries_per_link = 5       # tentativas por link (mesmo link)

            direct_url = None
            link_idx = 0

            while link_idx < max_link_attempts and downloaded_path is None:
                # Para 1fichier com engine, pula a resolução via Kitsune e baixa diretamente
                if use_fichier_engine:
                    # Tenta baixar até max_retries_per_link vezes com o engine
                    link_ok = False
                    for attempt in range(1, max_retries_per_link + 1):
                        # Verifica se o usuário cancelou
                        if cancel_event.is_set():
                            download_error = "cancelado pelo usuário"
                            glog.log(
                                f"Download de {item_name} cancelado pelo usuário",
                                section="download",
                            )
                            break

                        if attempt > 1:
                            glog.log(
                                f"Nova tentativa {attempt}/{max_retries_per_link} para {item_name} "
                                f"(1fichier-dl engine)...",
                                section="download",
                            )
                            await asyncio.sleep(3)

                        # Callback de atualização do progresso no Telegram
                        async def on_progress(percent, speed, eta, downloaded, total, tool_name="1fichier-dl"):
                            tool_emoji = "📥" if tool_name == "1fichier-dl" else "⚡"
                            text = (
                                f"{summary_text}\n\n"
                                f"{history}"
                                f"⬇️ **Baixando {item_name}** [{server}] ({tool_name}) (link {link_idx + 1}):\n"
                                f"📊 Progresso: `{percent}%` ({downloaded} / {total})\n"
                                f"⚡ Velocidade: `{speed}` | ⏳ Restante: `{eta}`"
                            )
                            keyboard = [
                                [InlineKeyboardButton(
                                    "❌ Cancelar download",
                                    callback_data=f"cancel_download_{user.id}"
                                )]
                            ]
                            reply_markup = InlineKeyboardMarkup(keyboard)
                            try:
                                await status_msg.edit_text(
                                    text, parse_mode="Markdown", reply_markup=reply_markup
                                )
                            except Exception as e:
                                logger.warning(
                                    f"Falha ao editar mensagem com botão cancelar: {e}"
                                )

                        try:
                            downloaded_path = await fichier_downloader.download_1fichier_file(
                                url=raw_url,
                                output_dir=game_dir,
                                progress_callback=on_progress,
                                cancel_event=cancel_event,
                                password=config.FICHIER_DL_PASSWORD or None,
                                proxy=config.FICHIER_DL_PROXY or None,
                                timeout=config.FICHIER_DL_TIMEOUT,
                                overwrite=config.FICHIER_DL_OVERWRITE,
                            )
                            download_error = None
                            link_ok = True
                            break  # Sucesso
                        except asyncio.CancelledError:
                            download_error = "cancelado pelo usuário"
                            glog.log(
                                f"Download de {item_name} cancelado pelo usuário",
                                section="download",
                            )
                            break
                        except Exception as e:
                            error_msg = str(e)
                            download_error = error_msg
                            if _is_permanent_download_error(error_msg):
                                glog.log(
                                    f"Erro permanente no download de {item_name}; "
                                    f"não adianta repetir: {error_msg}",
                                    section="download", level="WARNING",
                                )
                                link_idx = max_link_attempts
                                break
                            # Detecta erro de conexão / servidor inacessível
                            is_connection_error = any(
                                kw in error_msg.lower()
                                for kw in (
                                    "servidor não encontrado", "server not found",
                                    "connection refused", "connection timed out",
                                    "dns", "name or service not known",
                                    "unreachable", "timeout",
                                )
                            )
                            if is_connection_error:
                                glog.log(
                                    f"🚫 Servidor inacessível para {item_name} "
                                    f"(1fichier-dl, tentativa {attempt}/{max_retries_per_link}): {error_msg}",
                                    section="download", level="WARNING",
                                )
                                link_idx = max_link_attempts
                                break
                            glog.log(
                                f"Falha no download 1fichier-dl do {item_name} "
                                f"(tentativa {attempt}/{max_retries_per_link}): {error_msg}",
                                section="download", level="WARNING",
                            )

                    if link_ok:
                        break  # Sai do while de links diferentes

                    # Se chegou aqui, falhou com o engine. Tenta o próximo link (se houver).
                    link_idx += 1
                    continue

                # Fluxo padrão: resolve link direto (Kitsune/Zen) e baixa com aria2c/curl
                # Resolve um link direto (novo a cada iteração do while)
                if link_idx == 0 or downloaded_path is None:
                    try:
                        resolved = await resolver.resolve_download_url(raw_url)
                        direct_url = resolved.url
                        resolved_cookies = resolved.cookies
                    except resolver.ResolverHumanCheckError as e:
                        # CAPTCHA/Turnstile: nenhuma nova tentativa vai resolver sozinha.
                        download_error = str(e)
                        glog.log(
                            f"Verificação humana necessária para {item_name}: {e}",
                            section="download", level="ERROR",
                        )
                        link_idx = max_link_attempts
                        continue
                    except Exception as e:
                        download_error = f"resolução falhou: {e}"
                        glog.log(
                            f"Falha ao resolver link do {item_name} (link {link_idx + 1}): {e}",
                            section="download", level="ERROR",
                        )
                        link_idx += 1
                        continue

                glog.log(
                    f"URL direta resolvida (link {link_idx + 1}): {direct_url}",
                    section="download",
                )

                # Após resolver, se o link direto for 1fichier (ex: resolvido de
                # downloadgameps3.net), usa o engine 1fichier-dl em vez do aria2c/curl
                use_fichier_engine = (
                    "1fichier" in (direct_url or "").lower()
                    and config.FICHIER_DL_USE_ENGINE
                )

                if use_fichier_engine:
                    glog.log(
                        f"Link resolvido é 1fichier, usando engine 1fichier-dl para {item_name}",
                        section="download",
                    )
                    # Tenta baixar até max_retries_per_link vezes com o engine
                    link_ok = False
                    for attempt in range(1, max_retries_per_link + 1):
                        # Verifica se o usuário cancelou
                        if cancel_event.is_set():
                            download_error = "cancelado pelo usuário"
                            glog.log(
                                f"Download de {item_name} cancelado pelo usuário",
                                section="download",
                            )
                            break

                        if attempt > 1:
                            glog.log(
                                f"Nova tentativa {attempt}/{max_retries_per_link} para {item_name} "
                                f"(1fichier-dl engine, link resolvido)...",
                                section="download",
                            )
                            await asyncio.sleep(3)

                        # Callback de atualização do progresso no Telegram
                        async def on_progress(percent, speed, eta, downloaded, total, tool_name="1fichier-dl"):
                            tool_emoji = "📥" if tool_name == "1fichier-dl" else "⚡"
                            text = (
                                f"{summary_text}\n\n"
                                f"{history}"
                                f"⬇️ **Baixando {item_name}** [{server}] ({tool_name}) (link {link_idx + 1}):\n"
                                f"📊 Progresso: `{percent}%` ({downloaded} / {total})\n"
                                f"⚡ Velocidade: `{speed}` | ⏳ Restante: `{eta}`"
                            )
                            keyboard = [
                                [InlineKeyboardButton(
                                    "❌ Cancelar download",
                                    callback_data=f"cancel_download_{user.id}"
                                )]
                            ]
                            reply_markup = InlineKeyboardMarkup(keyboard)
                            try:
                                await status_msg.edit_text(
                                    text, parse_mode="Markdown", reply_markup=reply_markup
                                )
                            except Exception as e:
                                logger.warning(
                                    f"Falha ao editar mensagem com botão cancelar: {e}"
                                )

                        try:
                            downloaded_path = await fichier_downloader.download_1fichier_file(
                                url=direct_url,
                                output_dir=game_dir,
                                progress_callback=on_progress,
                                cancel_event=cancel_event,
                                password=config.FICHIER_DL_PASSWORD or None,
                                proxy=config.FICHIER_DL_PROXY or None,
                                timeout=config.FICHIER_DL_TIMEOUT,
                                overwrite=config.FICHIER_DL_OVERWRITE,
                            )
                            download_error = None
                            link_ok = True
                            break  # Sucesso
                        except asyncio.CancelledError:
                            download_error = "cancelado pelo usuário"
                            glog.log(
                                f"Download de {item_name} cancelado pelo usuário",
                                section="download",
                            )
                            break
                        except Exception as e:
                            error_msg = str(e)
                            download_error = error_msg
                            if _is_permanent_download_error(error_msg):
                                glog.log(
                                    f"Erro permanente no download de {item_name}; "
                                    f"não adianta repetir: {error_msg}",
                                    section="download", level="WARNING",
                                )
                                link_idx = max_link_attempts
                                break
                            # Detecta erro de conexão / servidor inacessível
                            is_connection_error = any(
                                kw in error_msg.lower()
                                for kw in (
                                    "servidor não encontrado", "server not found",
                                    "connection refused", "connection timed out",
                                    "dns", "name or service not known",
                                    "unreachable", "timeout",
                                )
                            )
                            if is_connection_error:
                                glog.log(
                                    f"🚫 Servidor inacessível para {item_name} "
                                    f"(1fichier-dl, tentativa {attempt}/{max_retries_per_link}): {error_msg}",
                                    section="download", level="WARNING",
                                )
                                link_idx = max_link_attempts
                                break
                            glog.log(
                                f"Falha no download 1fichier-dl do {item_name} "
                                f"(tentativa {attempt}/{max_retries_per_link}): {error_msg}",
                                section="download", level="WARNING",
                            )

                    if link_ok:
                        break  # Sai do while de links diferentes

                    # Se chegou aqui, falhou com o engine. Tenta o próximo link (se houver).
                    link_idx += 1
                    continue

                # Tenta baixar o mesmo link até max_retries_per_link vezes
                link_ok = False
                for attempt in range(1, max_retries_per_link + 1):
                    # Verifica se o usuário cancelou
                    if cancel_event.is_set():
                        download_error = "cancelado pelo usuário"
                        glog.log(
                            f"Download de {item_name} cancelado pelo usuário",
                            section="download",
                        )
                        break

                    if attempt > 1:
                        glog.log(
                            f"Nova tentativa {attempt}/{max_retries_per_link} para {item_name} "
                            f"(resolvendo link novo)...",
                            section="download",
                        )
                        await asyncio.sleep(3)
                        # Links do Akirabox são temporários e de uso único; reutilizar
                        # o mesmo direct_url nas 5 tentativas garantia 403/404.
                        try:
                            resolved = await resolver.resolve_download_url(raw_url)
                            direct_url = resolved.url
                            resolved_cookies = resolved.cookies
                            glog.log(
                                f"Novo link resolvido (tentativa {attempt}): {direct_url[:100]}",
                                section="download",
                            )
                        except resolver.ResolverHumanCheckError as e:
                            download_error = str(e)
                            glog.log(
                                f"Verificação humana necessária para {item_name}: {e}",
                                section="download", level="ERROR",
                            )
                            link_idx = max_link_attempts
                            break
                        except Exception as e:
                            download_error = f"resolução falhou: {e}"
                            glog.log(
                                f"Falha ao resolver novo link de {item_name} "
                                f"(tentativa {attempt}): {e}",
                                section="download", level="WARNING",
                            )
                            await asyncio.sleep(3)
                            continue

                    # Callback de atualização do progresso no Telegram
                    async def on_progress(percent, speed, eta, downloaded, total, tool_name="aria2c"):
                        tool_emoji = "⚡" if tool_name == "aria2c" else "🌐"
                        text = (
                            f"{summary_text}\n\n"
                            f"{history}"
                            f"⬇️ **Baixando {item_name}** [{server}] ({tool_name}) (link {link_idx + 1}):\n"
                            f"📊 Progresso: `{percent}%` ({downloaded} / {total})\n"
                            f"⚡ Velocidade: `{speed}` | ⏳ Restante: `{eta}`"
                        )
                        keyboard = [
                            [InlineKeyboardButton(
                                "❌ Cancelar download",
                                callback_data=f"cancel_download_{user.id}"
                            )]
                        ]
                        reply_markup = InlineKeyboardMarkup(keyboard)
                        try:
                            await status_msg.edit_text(
                                text, parse_mode="Markdown", reply_markup=reply_markup
                            )
                        except Exception as e:
                            logger.warning(
                                f"Falha ao editar mensagem com botão cancelar: {e}"
                            )

                    try:
                        # 1fichier requer curl (aria2c recebe 410/Gone)
                        use_curl = "1fichier" in direct_url.lower()
                        downloaded_path = await downloader.download_file(
                            url=direct_url,
                            output_dir=game_dir,
                            progress_callback=on_progress,
                            cancel_event=cancel_event,
                            use_curl=use_curl,
                            cookies=resolved_cookies,
                        )
                        download_error = None
                        link_ok = True
                        break  # Sucesso com este link
                    except asyncio.CancelledError:
                        download_error = "cancelado pelo usuário"
                        glog.log(
                            f"Download de {item_name} cancelado pelo usuário",
                            section="download",
                        )
                        break
                    except Exception as e:
                        error_msg = str(e)
                        download_error = error_msg
                        # Detecta erro de conexão / servidor inacessível
                        is_connection_error = any(
                            kw in error_msg.lower()
                            for kw in (
                                "servidor não encontrado", "server not found",
                                "connection refused", "connection timed out",
                                "dns", "name or service not known",
                                "unreachable", "timeout",
                            )
                        )
                        if is_connection_error:
                            glog.log(
                                f"🚫 Servidor inacessível para {item_name} "
                                f"(link {link_idx + 1}, tentativa {attempt}/{max_retries_per_link}): {error_msg}",
                                section="download", level="WARNING",
                            )
                            # Marca o link_idx para pular diretamente para o próximo link
                            # (não faz sentido tentar o mesmo link inacessível várias vezes)
                            link_idx = max_link_attempts
                            break
                        glog.log(
                            f"Falha no download do {item_name} "
                            f"(link {link_idx + 1}, tentativa {attempt}/{max_retries_per_link}): {error_msg}",
                            section="download", level="WARNING",
                        )

                if link_ok:
                    break  # Sai do while de links diferentes

                # Se chegou aqui, falhou com este link. Tenta o próximo link.
                link_idx += 1

            # Remove o evento de cancelamento ao terminar
            active_downloads.pop(user.id, None)

            if download_error is not None:
                failed_items.append(f"{item_name} (download falhou após {max_link_attempts} links x {max_retries_per_link} tentativas: {download_error})")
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
            await status_msg.edit_text(
                f"{summary_text}\n\n{history}📦 Processando/extraindo **{item_name}** [{server}]...",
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
            failed_detail = "\n".join(f"• {item}" for item in failed_items)
            await status_msg.edit_text(
                f"{summary_text}\n\n❌ **Não foi possível baixar nenhum arquivo.**\n"
                f"Motivos:\n{failed_detail}\n\n"
                f"Tente novamente mais tarde ou escolha outro jogo.",
                parse_mode="Markdown"
            )
            finish_status = "FALHOU_DOWNLOAD"
            return

        # 5. Instalação no PS4
        glog.section("5. Instalação no PS4")
        await status_msg.edit_text(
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
            await status_msg.edit_text(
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
            await status_msg.edit_text(f"❌ Ocorreu um erro: `{str(e)}`", parse_mode="Markdown")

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

        await status_msg.edit_text(
            f"🚀 **Enviando para o PS4 ({idx}/{len(pkgs)}):**\n`{pkg.name}`\n\nAguarde...",
            parse_mode="Markdown"
        )
        success = await ps4_installer.send_pkg_to_ps4(pkg)
        if glog:
            glog.log(f"Resultado do envio de {pkg.name}: {'sucesso' if success else 'aviso/erro'}", section="ps4")
        if not success:
            await status_msg.edit_text(
                f"⚠️ O DirectPackageInstaller retornou um aviso ao enviar `{pkg.name}`. Verifique a tela do PS4.",
                parse_mode="Markdown"
            )
            await asyncio.sleep(2)

    if glog:
        glog.log(f"Todos os {len(pkgs)} PKGs foram transmitidos para o PS4.", section="ps4")

    await status_msg.edit_text(
        f"🎉 **Instalação disparada com sucesso!**\n\n"
        f"O jogo **{game_title}** ({len(pkgs)} arquivos) foi transmitido para o PS4.\n"
        f"Acompanhe o término da instalação na tela de downloads do console.",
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


def main():
    if not config.TELEGRAM_BOT_TOKEN or config.TELEGRAM_BOT_TOKEN == "seu_token_telegram_aqui":
        print("ERRO: TELEGRAM_BOT_TOKEN não está preenchido no seu arquivo .env!")
        print("Edite o arquivo /home/veli/Projects/ps4-games-downloader/.env com suas credenciais.")
        return

    app = ApplicationBuilder().token(config.TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("help", start_command))
    app.add_handler(CallbackQueryHandler(button_callback_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_game_request))

    print("🤖 Bot Telegram iniciado com sucesso! Pressione Ctrl+C para parar.")
    app.run_polling()


if __name__ == "__main__":
    main()
