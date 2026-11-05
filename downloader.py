import asyncio
import re
import os
import sys
import time
import logging
import subprocess
from pathlib import Path
from typing import Callable, Optional
from config import DOWNLOAD_DIR, ARIA2C_MAX_CONNECTIONS, ARIA2C_SPLIT

logger = logging.getLogger(__name__)

PROGRESS_REGEX = re.compile(r"\[#[a-f0-9]+\s+([^\s/]+)/([^\s(]+)\((\d+)%\)\s+.*?DL:([^\s]+)(?:\s+ETA:([^\s\]]+))?")

# Integração com o engine do 1fichier-dl-cli (usa aria2c como backend)
_FICHIER_ENGINE_PATH = os.path.expanduser("~/Projects/1fichier-dl-cli")
if _FICHIER_ENGINE_PATH not in sys.path:
    sys.path.insert(0, _FICHIER_ENGINE_PATH)

try:
    from core.download.engine import Downloader as FichierDownloader, DownloadResult as FichierDownloadResult
except Exception as e:
    logger.warning(f"Não foi possível importar o engine do 1fichier-dl: {e}")
    FichierDownloader = None


async def download_file(
    url: str,
    output_dir: Optional[Path] = None,
    custom_filename: Optional[str] = None,
    progress_callback: Optional[Callable[[int, str, str, str, str], asyncio.Future | None]] = None,
    max_retries: int = 5,
    retry_delay: float = 5.0,
    cancel_event: Optional[asyncio.Event] = None,
    connections: Optional[int] = None,
    split: Optional[int] = None,
    use_curl: bool = False,
) -> Path:
    """
    Baixa um arquivo utilizando aria2c (ou curl quando use_curl=True) em múltiplos segmentos.
    Notifica o progresso através de progress_callback(percent, speed, eta, downloaded, total).
    Retorna o Path do arquivo baixado.
    Se cancel_event for fornecido e for setado, o download é interrompido.
    Quando attempt >= 6, reduz para 1 conexão (fallback para rate-limiting 403).
    """
    target_dir = output_dir or DOWNLOAD_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    # Usa o engine do 1fichier-dl-cli com backend aria2c para links do 1fichier
    if "1fichier" in url.lower():
        return await _download_with_1fichier_engine(
            url=url,
            output_dir=target_dir,
            custom_filename=custom_filename,
            progress_callback=progress_callback,
            cancel_event=cancel_event,
        )

    # Usa valores do config se não forem sobrescritos
    max_conn = connections if connections is not None else ARIA2C_MAX_CONNECTIONS
    max_split = split if split is not None else ARIA2C_SPLIT

    def build_cmd() -> list[str]:
        c = [
            "aria2c",
            "-d", str(target_dir),
            "-x", str(max_conn),
            "-s", str(max_split),
            "-k", "1M",
            "--summary-interval=2",
            "--console-log-level=warn",
            "--file-allocation=none",
            "--allow-overwrite=true",
        ]
        if custom_filename:
            c.extend(["-o", custom_filename])
        c.append(url)
        return c

    cmd = build_cmd()
    tool_name = "aria2c"

    last_error: Optional[Exception] = None

    for attempt in range(1, max_retries + 2):
        if attempt > 1:
            logger.warning(
                f"Tentativa {attempt}/{max_retries + 1} para {url} (erro anterior: {last_error})"
            )
            # Fallback: na 6ª tentativa em diante, reduz para 1 conexão
            # para contornar rate-limiting 403 do servidor de download.
            if attempt >= 6:
                max_conn = 1
                max_split = 1
                cmd = build_cmd()
                logger.warning(
                    f"Fallback 1 conexão na tentativa {attempt}: "
                    f"reduzindo conexões para {max_conn} e split para {max_split}"
                )
            await asyncio.sleep(retry_delay)

        logger.info(f"Iniciando download aria2c (tentativa {attempt}) no diretório: {target_dir}")
        logger.info(f"Comando aria2c: {' '.join(cmd)}")
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT
        )

        last_update_time = 0
        final_filename = custom_filename

        while True:
            # Verifica se o cancelamento foi solicitado
            if cancel_event is not None and cancel_event.is_set():
                logger.warning(f"Cancelamento detectado para download de {url}")
                try:
                    process.kill()
                except Exception:
                    pass
                await process.wait()
                raise asyncio.CancelledError("Download cancelado pelo usuário")

            try:
                line = await asyncio.wait_for(process.stdout.readline(), timeout=1.0)
            except asyncio.TimeoutError:
                continue

            if not line:
                break

            line_str = line.decode("utf-8", errors="replace").strip()
            if not line_str:
                continue

            # Detecta arquivo de destino pelo log de NOTICE do aria2c
            # Ex: "11/21 18:51:40 [NOTICE] Download completo: /mnt/HDD/Downloads/PS4/game.pkg"
            if "[NOTICE] Download completo:" in line_str or "[NOTICE] Download complete:" in line_str:
                parts = line_str.split(":", 2)
                if len(parts) >= 3:
                    final_filename = parts[2].strip()

            # Parse de progresso
            match = PROGRESS_REGEX.search(line_str)
            if match:
                downloaded = match.group(1)
                total = match.group(2)
                percent = int(match.group(3))
                speed = match.group(4)
                eta = match.group(5) or "--"

                current_time = time.monotonic()
                # Throttle para não bombardear o Telegram (a cada 3 segundos ou quando 100%)
                if progress_callback and (current_time - last_update_time >= 3.0 or percent == 100):
                    last_update_time = current_time
                    try:
                        cb_res = progress_callback(percent, speed, eta, downloaded, total, tool_name)
                        if asyncio.iscoroutine(cb_res):
                            await cb_res
                    except Exception as e:
                        logger.warning(f"Erro no callback de progresso: {e}")

        await process.wait()

        if process.returncode == 0:
            # Verifica se o arquivo baixado parece válido (não é HTML/index.html
            # de servidores como 1fichier que retornam página de espera).
            result_path: Optional[Path] = None
            if final_filename and Path(final_filename).exists():
                result_path = Path(final_filename)
            else:
                files = sorted(target_dir.glob("*"), key=lambda f: f.stat().st_mtime, reverse=True)
                if files:
                    result_path = files[0]

            if result_path and _is_valid_downloaded_file(result_path):
                logger.info(f"Download concluído e validado: {result_path.name} ({result_path.stat().st_size / (2**20):.1f} MB)")
                last_error = None
                break
            else:
                # Arquivo inválido (ex: index.html do 1fichier): trata como falha e tenta novamente.
                last_error = RuntimeError(
                    f"Arquivo baixado parece inválido (não é um pacote PKG): {result_path.name if result_path else 'desconhecido'}"
                )
                logger.warning(
                    f"Download falhou (tentativa {attempt}): arquivo inválido para {url}"
                )
                # Remove o arquivo inválido para não confundir tentativas futuras
                try:
                    if result_path and result_path.exists():
                        result_path.unlink()
                except Exception:
                    pass
                continue

        # Código 22 = HTTP 404 (arquivo não encontrado / link expirado)
        # Código 403 = servidor rejeita (rate-limiting por muitas conexões)
        # Código 8 = servidor remoto não suporta range / falha de conexão
        last_error = RuntimeError(f"O aria2c finalizou com código de erro {process.returncode}")
        logger.warning(
            f"Download falhou (tentativa {attempt}): código {process.returncode} para {url}"
        )

    if last_error is not None:
        # Fallback: tenta curl quando o aria2c esgotou todas as tentativas.
        # O curl consegue baixar do Akirabox mesmo quando o aria2c recebe 403.
        logger.warning(
            f"Aria2c esgotou todas as {max_retries + 1} tentativas para {url}. "
            f"Tentando fallback com curl..."
        )
        try:
            return await _download_with_curl(
                url=url,
                output_dir=target_dir,
                custom_filename=custom_filename,
                cancel_event=cancel_event,
            )
        except Exception as curl_error:
            logger.error(f"Curl fallback também falhou: {curl_error}")
            raise last_error

    raise RuntimeError(f"Download não conseguiu produzir um arquivo válido para {url}")


async def _download_with_curl(
    url: str,
    output_dir: Path,
    custom_filename: Optional[str] = None,
    cancel_event: Optional[asyncio.Event] = None,
) -> Path:
    """
    Baixa um arquivo utilizando curl como fallback quando o aria2c falha.
    O curl consegue baixar do Akirabox mesmo quando o aria2c recebe 403.
    """
    target_dir = output_dir or DOWNLOAD_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    output_path = target_dir / custom_filename if custom_filename else target_dir
    tool_name = "curl"

    cmd = [
        "curl",
        "-L",  # segue redirects
        "-C", "-",  # continua download interrompido
        "--connect-timeout", "30",
        "--max-time", "86400",  # 24h máximo
        "--retry", "3",
        "--retry-delay", "10",
        "-A", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "-e", "https://akirabox.com/",
        "-o", str(output_path),
        url,
    ]

    logger.info(f"Iniciando download curl (fallback) no diretório: {target_dir}")
    logger.info(f"Comando curl: {' '.join(cmd[:6])} ... {url[:80]}...")

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT
    )

    while True:
        if cancel_event is not None and cancel_event.is_set():
            logger.warning(f"Cancelamento detectado para download curl de {url}")
            try:
                process.kill()
            except Exception:
                pass
            await process.wait()
            raise asyncio.CancelledError("Download cancelado pelo usuário")

        try:
            line = await asyncio.wait_for(process.stdout.readline(), timeout=1.0)
        except asyncio.TimeoutError:
            continue

        if not line:
            break

        line_str = line.decode("utf-8", errors="replace").strip()
        if not line_str:
            continue

        logger.debug(f"curl: {line_str}")

    await process.wait()

    if process.returncode != 0:
        raise RuntimeError(f"O curl finalizou com código de erro {process.returncode}")

    # Determina o arquivo baixado
    if custom_filename:
        result = output_path
    else:
        # curl com -o salva com o nome da URL; procura o arquivo mais recente
        files = sorted(target_dir.glob("*"), key=lambda f: f.stat().st_mtime, reverse=True)
        result = files[0] if files else None

    if result and result.exists() and _is_valid_downloaded_file(result):
        logger.info(f"Download curl concluído e validado: {result.name} ({result.stat().st_size / (2**20):.1f} MB)")
        return result

    raise RuntimeError(f"Download curl não produziu um arquivo válido para {url}")


def _is_valid_downloaded_file(path: Path) -> bool:
    """
    Verifica se o arquivo baixado parece ser um pacote válido (não é HTML de
    página de espera/captcha, como o 1fichier costuma retornar).
    """
    try:
        if not path.exists() or path.stat().st_size == 0:
            return False

        # Arquivos muito pequenos (menos de 1 KB) suspeitos
        if path.stat().st_size < 1024:
            return False

        # Lê os primeiros bytes para detectar HTML
        with open(path, "rb") as f:
            header = f.read(8)
        if header.startswith(b"<!DOCTYPE") or header.startswith(b"<html") or header.startswith(b"<HTML"):
            return False

        # Extensão suspeita
        if path.suffix.lower() in (".html", ".htm"):
            return False

        return True
    except Exception:
        return False


class _FichierReporter:
    """Adapta o DownloadReporter do engine do 1fichier-dl para o
    progress_callback do downloader.py."""

    def __init__(self, callback: Callable[[int, str, str, str, str], asyncio.Future | None], loop: asyncio.AbstractEventLoop):
        self._callback = callback
        self._loop = loop

    def on_status(self, message: str) -> None:
        logger.info(f"1fichier engine: {message}")

    def on_progress(self, downloaded: int, total: int, speed: float) -> None:
        if not self._callback:
            return
        percent = int(100 * downloaded / total) if total else 0
        speed_str = f"{speed / 1024:.1f}KiB/s"
        eta_str = "--"
        if total and speed > 0:
            remaining = total - downloaded
            eta_sec = remaining / speed
            eta_str = f"{int(eta_sec // 60)}m{int(eta_sec % 60)}s"
        # Agenda o callback no loop do asyncio
        asyncio.run_coroutine_threadsafe(
            self._callback(percent, speed_str, eta_str, str(downloaded), str(total), "aria2c"),
            self._loop,
        )

    def on_complete(self, result: FichierDownloadResult) -> None:
        logger.info(f"1fichier download completo: {result.path} ({result.size} bytes)")


async def _download_with_1fichier_engine(
    url: str,
    output_dir: Path,
    custom_filename: Optional[str] = None,
    progress_callback: Optional[Callable[[int, str, str, str, str], asyncio.Future | None]] = None,
    cancel_event: Optional[asyncio.Event] = None,
) -> Path:
    """
    Baixa um arquivo do 1fichier usando o engine do 1fichier-dl-cli com backend aria2c.
    O engine resolve o link direto via POST e entrega a transferência ao aria2c,
    que faz o download real com múltiplas conexões e suporte a resume (.unfinished).
    """
    if FichierDownloader is None:
        raise RuntimeError("Engine do 1fichier-dl não está disponível")

    target_dir = output_dir or DOWNLOAD_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    loop = asyncio.get_running_loop()
    reporter = _FichierReporter(progress_callback, loop) if progress_callback else None

    downloader = FichierDownloader(
        output_dir=str(target_dir),
        timeout=60,
        reporter=reporter,
        overwrite=False,
        aria2c=True,
        aria2c_path="aria2c",
        aria2c_connections=ARIA2C_MAX_CONNECTIONS,
    )

    logger.info(f"Iniciando download 1fichier via engine (aria2c backend) para: {url}")
    logger.info(f"Diretório de destino: {target_dir}")

    try:
        result = await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: downloader.download(url, filename=custom_filename),
        )
    except Exception as e:
        logger.error(f"Engine do 1fichier falhou: {e}")
        raise

    result_path = Path(result.path)
    if result_path and result_path.exists() and _is_valid_downloaded_file(result_path):
        logger.info(
            f"Download 1fichier concluído e validado: {result_path.name} "
            f"({result_path.stat().st_size / (2**20):.1f} MB)"
        )
        return result_path

    raise RuntimeError(f"Download 1fichier não produziu um arquivo válido para {url}")
