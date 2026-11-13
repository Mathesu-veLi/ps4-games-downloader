import asyncio
import hashlib
import re
import os
import time
import logging
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import unquote, urlparse, urlsplit

from config import DOWNLOAD_DIR, ARIA2C_MAX_CONNECTIONS, ARIA2C_SPLIT
import config

logger = logging.getLogger(__name__)


PROGRESS_REGEX = re.compile(r"\[#[a-f0-9]+\s+([^\s/]+)/([^\s(]+)\((\d+)%\)\s+.*?DL:([^\s]+)(?:\s+ETA:([^\s\]]+))?")

# O aria2c informa o motivo real da recusa numa linha como
# "errorCode=22 The response status is not successful. status=403"
# (em sistemas em português a mensagem sai como "estado=403").
STATUS_REGEX = re.compile(r"(?:status|estado)=(\d{3})")

# Status que indicam servidor ocupado/limitando: o link continua bom, só precisa esperar.
_TRANSIENT_STATUSES = {429, 502, 503, 504}
_TRANSIENT_BACKOFF = 15.0  # segundos, multiplicado pelo número da tentativa
# Hosts cujo gateway responde com um redirect para uma URL assinada do CDN.
_GATEWAY_HOSTS = ("akirabox.",)
_CURL_PROGRESS_INTERVAL = 3.0  # segundos entre notificações de progresso do curl

_TOKEN_SEGMENT_REGEX = re.compile(r"^[A-Za-z0-9_.~-]{24,}$")
_URL_IN_TEXT_REGEX = re.compile(r"https?://[^\s'\"]+")

_PROBE_MARK = "__PROBE__"
_CONTENT_RANGE_REGEX = re.compile(r"^content-range:\s*bytes\s+\d+-\d+/(\d+)", re.I | re.M)
_CONTENT_LENGTH_REGEX = re.compile(r"^content-length:\s*(\d+)", re.I | re.M)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

_KNOWN_SUFFIXES = {".pkg", ".rar", ".zip", ".7z"}


class DownloadError(RuntimeError):
    """Falha de download com a causa já identificada (ferramenta, código e status HTTP)."""

    def __init__(
        self,
        message: str,
        *,
        tool: str = "aria2c",
        exit_code: Optional[int] = None,
        http_status: Optional[int] = None,
    ):
        super().__init__(message)
        self.tool = tool
        self.exit_code = exit_code
        self.http_status = http_status


def _safe_filename(name: Optional[str]) -> Optional[str]:
    """Normaliza um nome de arquivo vindo da URL/cabeçalho, sem permitir caminhos."""
    if not name:
        return None
    name = Path(unquote(name)).name.strip()
    name = re.sub(r"[\x00-\x1f/\\]", "_", name)
    if len(name) > 180:
        stem, dot, ext = name.rpartition(".")
        name = (stem[:170] + dot + ext[:10]) if dot else name[:180]
    return name or None


def _filename_from_url(url: str) -> Optional[str]:
    """Extrai um nome de arquivo útil do path da URL.

    URLs como ``.../folder/file`` ou ``/archives/25671`` não têm nome de arquivo
    real; nesses casos retorna None para o chamador gerar um nome temporário.
    """
    name = _safe_filename(Path(unquote(urlparse(url).path)).name)
    if not name or name.lower() in {"file", "index.html", "download", "arquivo"}:
        return None
    if "." not in name:
        return None
    return name


def _fallback_filename(url: str) -> str:
    digest = hashlib.sha1(url.encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"download_{digest}.bin"


def _referer_for(url: str) -> str:
    """Referer plausível para os servidores que checam a origem do download."""
    host = urlparse(url).netloc.lower()
    if "akirabox" in host:
        return "https://akirabox.to/"
    if host:
        return f"{urlparse(url).scheme or 'https'}://{host}/"
    return "https://akirabox.to/"


def _sniff_suffix(path: Path) -> Optional[str]:
    """Descobre a extensão real pelo conteúdo (PKG/RAR/7z/ZIP)."""
    try:
        with open(path, "rb") as f:
            head = f.read(16)
    except OSError:
        return None
    if head.startswith(b"\x7fPKG"):
        return ".pkg"
    if head.startswith(b"Rar!\x1a\x07"):
        return ".rar"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return ".7z"
    if head.startswith(b"PK\x03\x04"):
        return ".zip"
    return None


def _ensure_known_suffix(path: Path) -> Path:
    """Renomeia um download sem extensão para a extensão detectada no conteúdo."""
    if path.suffix.lower() in _KNOWN_SUFFIXES:
        return path
    suffix = _sniff_suffix(path)
    if not suffix:
        return path
    new_path = path.with_suffix(suffix)
    try:
        if new_path.exists():
            new_path.unlink()
        path.rename(new_path)
        logger.info(f"Arquivo renomeado para a extensão detectada: {new_path.name}")
        return new_path
    except OSError as e:
        logger.warning(f"Não foi possível renomear {path.name}: {e}")
        return path


def _is_1fichier_share_url(url: str) -> bool:
    """True apenas para links compartilhados do 1fichier (não para links diretos c-*.1fichier.com)."""
    host = urlparse(url).netloc.lower()
    if host in {"1fichier.com", "www.1fichier.com"}:
        return True
    return host.endswith(".1fichier.com") and not host.startswith(("c-", "a-", "d-"))


class LinkExpiredError(DownloadError):
    """O servidor recusou o link também para o curl: ele expirou e precisa ser re-resolvido."""


@dataclass(frozen=True)
class ProbeResult:
    """Resposta do servidor a uma requisição de teste feita com curl."""

    status: int  # 0 = o curl nem chegou a receber uma resposta
    final_url: str  # URL depois de seguir os redirects
    total_size: Optional[int] = None

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def link_dead(self) -> bool:
        """Status que significam link expirado ou recusado também para o curl."""
        return self.status in (401, 403, 404, 410)


async def _probe_with_curl(
    url: str,
    referer: str,
    cookies: Optional[dict] = None,
    timeout: int = 45,
) -> ProbeResult:
    """Pergunta ao servidor, só com curl, o que ele responde a este link.

    O curl aborta o GET assim que recebe os cabeçalhos (--max-filesize 1), então
    nenhum corpo de arquivo é baixado. Serve para separar "o link morreu" de "o
    servidor recusa o aria2c" e para descobrir a URL final depois dos redirects.
    """
    cmd = [
        "curl", "-sS", "-L",
        "--max-filesize", "1",
        "--connect-timeout", "20",
        "--max-time", str(timeout),
        "-A", USER_AGENT,
        "-e", referer,
        "-H", "Accept: */*",
        "-D", "-",
        "-o", os.devnull,
        "-w", f"\n{_PROBE_MARK} %{{http_code}} %{{url_effective}}\n",
    ]
    if cookies:
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
        cmd.extend(["-H", f"Cookie: {cookie_str}"])
    cmd.append(url)

    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout + 10)
    except (OSError, asyncio.TimeoutError) as e:
        logger.warning(f"Sonda curl falhou: {e}")
        if process is not None and process.returncode is None:
            process.kill()
        return ProbeResult(status=0, final_url=url)

    text = stdout.decode("utf-8", errors="replace")
    marks = [line for line in text.splitlines() if line.startswith(_PROBE_MARK)]
    if not marks:
        return ProbeResult(status=0, final_url=url)

    parts = marks[-1].split(" ", 2)
    try:
        status = int(parts[1])
    except (IndexError, ValueError):
        return ProbeResult(status=0, final_url=url)
    final_url = parts[2].strip() if len(parts) > 2 and parts[2].strip() else url

    # Com redirects há vários blocos de cabeçalhos; vale o da resposta final.
    sizes = _CONTENT_RANGE_REGEX.findall(text) or _CONTENT_LENGTH_REGEX.findall(text)
    total_size = int(sizes[-1]) if sizes and int(sizes[-1]) > 0 else None
    return ProbeResult(status=status, final_url=final_url, total_size=total_size)


def mask_url(url: str) -> str:
    """Esconde tokens da URL (segmentos longos do caminho e a query) para uso em logs.

    Links do Akirabox carregam o token de acesso no caminho; o nome do arquivo
    (com extensão conhecida) é mantido para o log continuar legível.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<url inválida>"
    segments = parts.path.split("/")
    masked = []
    for segment in segments:
        is_file = Path(segment).suffix.lower() in _KNOWN_SUFFIXES
        masked.append("***" if _TOKEN_SEGMENT_REGEX.match(segment) and not is_file else segment)
    query = "?***" if parts.query else ""
    return f"{parts.scheme}://{parts.netloc}{'/'.join(masked)}{query}"


def _mask_urls_in_text(text: str) -> str:
    """Aplica mask_url a toda URL que aparecer no texto (ex.: saída do aria2c)."""
    return _URL_IN_TEXT_REGEX.sub(lambda m: mask_url(m.group(0)), text)


def _loggable_cmd(cmd: list[str]) -> str:
    """Linha de comando sem cookies e com as URLs mascaradas, própria para log."""
    safe = []
    for arg in cmd:
        if arg.startswith("--header=Cookie:"):
            safe.append("--header=Cookie: ***")
        elif arg.startswith(("http://", "https://")):
            safe.append(mask_url(arg))
        else:
            safe.append(arg)
    return " ".join(safe)


def _enforce_expected_size(path: Path, expected: Optional[int]) -> None:
    """Confere o tamanho final com o que o servidor informou (quando a sonda o obteve).

    Um arquivo de tamanho diferente está truncado ou corrompido: é apagado para que
    a próxima execução não o trate como baixado.
    """
    if expected is None:
        return
    actual = path.stat().st_size
    if actual == expected:
        return
    try:
        path.unlink()
    except OSError:
        pass
    raise DownloadError(
        f"Tamanho final de {path.name} ({actual} bytes) difere do informado pelo "
        f"servidor ({expected} bytes); o arquivo foi descartado",
        tool="aria2c",
    )


def format_size(num: float) -> str:
    """Formata bytes no estilo do aria2c (ex.: 1.5GiB), para o callback de progresso."""
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(num) < 1024:
            return f"{num:.0f}{unit}" if unit == "B" else f"{num:.1f}{unit}"
        num /= 1024
    return f"{num:.1f}TiB"


def format_eta(seconds: float) -> str:
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes}m{secs}s"
    return f"{minutes}m{secs}s" if minutes else f"{secs}s"


def _aria2_env() -> dict[str, str]:
    """Ambiente do aria2c com mensagens em inglês, para o status HTTP ser reconhecido."""
    return {**os.environ, "LC_ALL": "C", "LANGUAGE": "C"}


def _aria2_control_file(output_path: Path) -> Path:
    """Arquivo .aria2 que o aria2c mantém enquanto o download está incompleto.

    É o sinal confiável de progresso retomável: o arquivo parcial é esparso e já
    aparece quase do tamanho final, então o tamanho dele não diz nada.
    """
    return output_path.with_name(output_path.name + ".aria2")


def _build_aria2c_cmd(
    url: str,
    target_dir: Path,
    output_name: str,
    connections: int,
    split: int,
    referer: str,
    cookies: Optional[dict] = None,
) -> list[str]:
    """Monta a linha de comando do aria2c (múltiplas conexões e retomada)."""
    cmd = [
        "aria2c",
        "-d", str(target_dir),
        "-o", output_name,
        "-x", str(connections),
        "-s", str(split),
        "-k", "1M",
        "--summary-interval=2",
        "--console-log-level=notice",
        "--enable-color=false",
        # Pré-aloca espaço contíguo no disco antes de baixar (falloc).
        # Em HD mecânico quase cheio, --file-allocation=none escreve aos pedaços
        # e fragmenta o arquivo, deixando o download muito lento.
        "--file-allocation=falloc",
        "--disk-cache=256M",  # agrupa escritas em disco (padrão do aria2c é 16M); mais rápido em HD
        "--allow-overwrite=true",
        "--auto-file-renaming=false",
        "--continue=true",  # retoma downloads interrompidos de onde parou
        "--max-tries=2",
        "--retry-wait=3",
        "--connect-timeout=30",
        "--timeout=60",
        f"--user-agent={USER_AGENT}",
        f"--referer={referer}",
        # Por padrão o aria2c anuncia "Accept: */*,application/metalink4+xml,..." e
        # "Want-Digest: SHA-512...", cabeçalhos que nenhum navegador/curl envia e que
        # servidores atrás de WAF recusam (status 403 -> aria2c sai com código 22).
        "--header=Accept: */*",
        "--header=Accept-Language: en-US,en;q=0.9",
        "--no-want-digest-header=true",
    ]
    # Cookies de sessão (ex: Turnstile) são passados como header Cookie
    # para o aria2c e para o curl fallback.
    if cookies:
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
        cmd.append(f"--header=Cookie: {cookie_str}")
    cmd.append(url)
    return cmd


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
    cookies: Optional[dict] = None,
) -> Path:
    """
    Baixa um arquivo utilizando aria2c (ou curl quando use_curl=True) em múltiplos segmentos.
    Notifica o progresso através de progress_callback(percent, speed, eta, downloaded, total).
    Retorna o Path do arquivo baixado.
    Se cancel_event for fornecido e for setado, o download é interrompido.
    Cookies de sessão (ex: Akirabox com Turnstile) são enviados como header Cookie
    para o aria2c e para o curl fallback.

    Links diretos do Akirabox já resolvidos (com cookies) são baixados com
    aria2c/curl (múltiplas conexões, retomada automática, sem diálogo de
    "salvar como). Não há fallback pelo navegador: se o download direto falhar,
    exceção é levantada para o chamador resolver um link novo.
    """
    target_dir = output_dir or DOWNLOAD_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    # Links compartilhados do 1fichier são entregues ao engine do
    # 1fichier-dl-cli (resolve + download em um passo). Links diretos
    # (c-*.1fichier.com) seguem pelo aria2c/curl normal.
    if _is_1fichier_share_url(url):
        import fichier_downloader

        return await fichier_downloader.download_1fichier_file(
            url=url,
            output_dir=target_dir,
            custom_filename=custom_filename,
            progress_callback=progress_callback,
            cancel_event=cancel_event,
            password=config.FICHIER_DL_PASSWORD or None,
            proxy=config.FICHIER_DL_PROXY or None,
            timeout=config.FICHIER_DL_TIMEOUT,
            overwrite=config.FICHIER_DL_OVERWRITE,
        )

    if use_curl:
        return await _download_with_curl(
            url=url,
            output_dir=target_dir,
            custom_filename=custom_filename,
            cancel_event=cancel_event,
            cookies=cookies,
        )

    # Sempre baixa para um nome previsível. O fallback "arquivo mais recente da
    # pasta" podia confundir um .pkg antigo (ou um HTML "file") com o download atual.
    output_name = (
        _safe_filename(custom_filename)
        or _filename_from_url(url)
        or _fallback_filename(url)
    )
    output_path = target_dir / output_name
    referer = _referer_for(url)

    # Usa valores do config se não forem sobrescritos
    max_conn = connections if connections is not None else ARIA2C_MAX_CONNECTIONS
    max_split = split if split is not None else ARIA2C_SPLIT

    tool_name = "aria2c"
    last_error: Optional[Exception] = None
    original_host = urlparse(url).netloc.lower()
    current_url = url
    probed = False
    expected_size: Optional[int] = None  # tamanho informado pelo servidor (vem da sonda)

    # O gateway do Akirabox responde com um redirect para uma URL assinada do CDN. Quando é
    # o próprio aria2c que segue esse redirect, o CDN devolve 403; a URL assinada obtida
    # pelo curl funciona no aria2c. Por isso o curl resolve o redirect antes e o aria2c
    # começa direto no CDN, com 8 conexões, sem gastar uma tentativa e uma espera à toa.
    if any(host in original_host for host in _GATEWAY_HOSTS):
        pre = await _probe_with_curl(url, referer, cookies)
        logger.info(
            f"Pré-resolução com curl: HTTP {pre.status or 'sem resposta'}; "
            f"URL final: {mask_url(pre.final_url)}"
        )
        if pre.link_dead:
            raise LinkExpiredError(
                f"Link recusado também pelo curl (HTTP {pre.status}); "
                f"é preciso gerar um novo link",
                tool="curl",
                http_status=pre.status,
            )
        if pre.ok and pre.final_url != url:
            current_url = pre.final_url
            expected_size = pre.total_size

    max_attempts = max_retries + 1
    attempt = 0
    while attempt < max_attempts:
        attempt += 1
        if attempt > 1:
            logger.warning(
                f"Tentativa {attempt}/{max_attempts} para {mask_url(url)} (erro anterior: {last_error})"
            )
            await asyncio.sleep(retry_delay)

        # Os cookies de sessão valem só para o host original (não vão para um CDN).
        same_host = urlparse(current_url).netloc.lower() == original_host
        cmd = _build_aria2c_cmd(
            current_url, target_dir, output_name, max_conn, max_split, referer,
            cookies if same_host else None,
        )
        logger.info(f"Iniciando download aria2c (tentativa {attempt}) no diretório: {target_dir}")
        logger.info(f"Comando aria2c: {_loggable_cmd(cmd)}")
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=_aria2_env(),
        )

        last_update_time = 0
        http_status: Optional[int] = None
        error_lines: deque[str] = deque(maxlen=6)

        while True:
            # Verifica se o cancelamento foi solicitado
            if cancel_event is not None and cancel_event.is_set():
                logger.warning(f"Cancelamento detectado para download de {mask_url(url)}")
                try:
                    process.kill()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    try:
                        process.kill()
                    except Exception:
                        pass
                    try:
                        await process.wait()
                    except Exception:
                        pass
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

            # Apenas diagnóstico; o caminho final é o output_path que definimos com -o.
            if "[NOTICE] Download completo:" in line_str or "[NOTICE] Download complete:" in line_str:
                logger.info(f"aria2c: {line_str}")

            # Guarda o motivo real de uma eventual falha (status HTTP e linhas de erro).
            status_match = STATUS_REGEX.search(line_str)
            if status_match:
                http_status = int(status_match.group(1))
            if "[ERROR]" in line_str or "errorCode=" in line_str:
                error_lines.append(line_str)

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

        if process.returncode == 0 and output_path.exists() and _is_valid_downloaded_file(output_path):
            _enforce_expected_size(output_path, expected_size)
            output_path = _ensure_known_suffix(output_path)
            logger.info(
                f"Download concluído e validado: {output_path.name} "
                f"({output_path.stat().st_size / (2**20):.1f} MB)"
            )
            return output_path

        if process.returncode == 0:
            # aria2c retornou sucesso, mas o conteúdo é uma página de erro/espera.
            last_error = RuntimeError(
                f"Arquivo baixado parece inválido (não é um pacote/arquivo real): {output_path.name}"
            )
            logger.warning(
                f"Download falhou (tentativa {attempt}): arquivo inválido para {mask_url(url)}"
            )
            try:
                if output_path.exists():
                    output_path.unlink()
            except Exception:
                pass
            continue

        # Código 22 = o servidor respondeu com status HTTP não bem-sucedido
        # (403, 404, 429, 5xx...); o status real vem na saída do aria2c.
        status_txt = f" (HTTP {http_status})" if http_status else ""
        last_error = DownloadError(
            f"O aria2c finalizou com código de erro {process.returncode}{status_txt}",
            tool="aria2c",
            exit_code=process.returncode,
            http_status=http_status,
        )
        logger.warning(
            f"Download falhou (tentativa {attempt}): código {process.returncode}"
            f"{status_txt} para {mask_url(url)}"
        )
        for error_line in error_lines:
            logger.warning(f"aria2c: {_mask_urls_in_text(error_line)}")

        # Há progresso retomável: o problema não é o primeiro contato com o servidor.
        # Se o servidor passou a recusar (token expirado no meio do download), um link
        # novo continua de onde parou, pois o nome do arquivo é o mesmo; senão repete.
        if _aria2_control_file(output_path).exists():
            if http_status in (401, 403, 404, 410):
                raise LinkExpiredError(
                    f"Link expirou durante o download (HTTP {http_status}); "
                    f"um novo link retoma de onde parou",
                    tool="aria2c",
                    exit_code=process.returncode,
                    http_status=http_status,
                )
            continue

        # Servidor ocupado ou limitando a taxa: espera e repete o mesmo link.
        if http_status in _TRANSIENT_STATUSES:
            wait = _TRANSIENT_BACKOFF * attempt
            logger.warning(f"HTTP {http_status}: servidor ocupado; aguardando {wait:.0f}s para repetir o mesmo link")
            await asyncio.sleep(wait)
            continue

        # Primeira falha: pergunta ao servidor, com curl, o que ele responde a este link.
        # Isso separa "o link morreu" de "o servidor recusa o aria2c" (o link funciona
        # para o curl) e revela a URL final depois dos redirects.
        if not probed:
            probed = True
            probe = await _probe_with_curl(url, referer, cookies)
            logger.info(
                f"Sonda curl: HTTP {probe.status or 'sem resposta'}; "
                f"URL final: {mask_url(probe.final_url)}"
            )
            expected_size = probe.total_size
            if probe.link_dead:
                raise LinkExpiredError(
                    f"Link recusado também pelo curl (HTTP {probe.status}); "
                    f"é preciso gerar um novo link",
                    tool="curl",
                    http_status=probe.status,
                )
            if probe.ok and probe.final_url != current_url:
                logger.info("O curl chegou ao arquivo; repetindo o aria2c na URL final dos redirects.")
                current_url = probe.final_url
                max_attempts += 1  # trocar de URL não gasta uma tentativa
                continue
            break

    # Último recurso: curl (1 conexão, com retomada). Só chega aqui quando a sonda mostrou
    # que o link funciona para o curl mas não para o aria2c (ou o servidor seguiu ocupado).
    # Se o aria2c deixou progresso (.aria2), o curl não pode continuar em cima do arquivo
    # esparso dele: o erro sobe e a próxima execução retoma com o aria2c.
    if _aria2_control_file(output_path).exists():
        raise last_error if last_error is not None else DownloadError(
            f"Download incompleto de {output_path.name}; retome com o aria2c"
        )
    logger.warning(f"aria2c não conseguiu baixar {output_name}; tentando curl (1 conexão, com retomada)...")
    try:
        return await _download_with_curl(
            url=url,
            output_dir=target_dir,
            custom_filename=output_name,
            cancel_event=cancel_event,
            cookies=cookies,
            expected_size=expected_size,
            progress_callback=progress_callback,
        )
    except Exception as curl_error:
        logger.error(f"Curl fallback também falhou: {curl_error}")
        if last_error is not None:
            raise last_error from curl_error
        raise DownloadError(
            f"Download não conseguiu produzir um arquivo válido para {mask_url(url)}", tool="curl"
        ) from curl_error


async def _download_with_curl(
    url: str,
    output_dir: Path,
    custom_filename: Optional[str] = None,
    cancel_event: Optional[asyncio.Event] = None,
    cookies: Optional[dict] = None,
    expected_size: Optional[int] = None,
    progress_callback: Optional[Callable[..., asyncio.Future | None]] = None,
) -> Path:
    """
    Baixa um arquivo utilizando curl como fallback quando o aria2c falha.
    O curl consegue baixar do Akirabox mesmo quando o aria2c recebe 403.
    Cookies de sessão (ex: Turnstile) são passados via --cookie quando fornecidos.
    """
    target_dir = output_dir or DOWNLOAD_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    output_name = (
        _safe_filename(custom_filename)
        or _filename_from_url(url)
        or _fallback_filename(url)
    )
    output_path = target_dir / output_name

    cmd = [
        "curl",
        "-sS",  # sem o medidor de progresso (usa \r e estoura o readline); erros continuam
        "-L",  # segue redirects
        "--fail",  # não salva página de erro HTTP (404/403) como se fosse o arquivo
        "--connect-timeout", "30",
        "--max-time", "86400",  # 24h máximo
        "--retry", "3",
        "--retry-delay", "10",
        "-A", USER_AGENT,
        "-e", _referer_for(url),
    ]
    # Passa cookies de sessão (ex: Turnstile) para o curl.
    if cookies:
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
        cmd.extend(["--cookie", cookie_str])
    cmd.extend(["-o", str(output_path)])
    # -C - só faz sentido quando já existe um arquivo parcial para continuar.
    if output_path.exists() and output_path.stat().st_size > 0:
        cmd.extend(["-C", "-"])
    cmd.append(url)

    logger.info(f"Iniciando download curl (fallback) no diretório: {target_dir}")
    logger.info(f"Comando curl: {' '.join(cmd[:6])} ... {mask_url(url)}")

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT
    )

    # O curl não imprime progresso legível: mede-se pelo tamanho do arquivo no disco.
    last_report = time.monotonic()
    last_size = output_path.stat().st_size if output_path.exists() else 0

    while True:
        now = time.monotonic()
        if progress_callback and now - last_report >= _CURL_PROGRESS_INTERVAL and output_path.exists():
            size = output_path.stat().st_size
            speed_bps = max(size - last_size, 0) / (now - last_report)
            total = expected_size or 0
            percent = min(int(size * 100 / total), 100) if total else 0
            eta = format_eta((total - size) / speed_bps) if total and speed_bps > 0 else "--"
            last_report, last_size = now, size
            try:
                cb_res = progress_callback(
                    percent, format_size(speed_bps), eta,
                    format_size(size), format_size(total) if total else "--", "curl",
                )
                if asyncio.iscoroutine(cb_res):
                    await cb_res
            except Exception as e:
                logger.warning(f"Erro no callback de progresso: {e}")

        if cancel_event is not None and cancel_event.is_set():
            logger.warning(f"Cancelamento detectado para download curl de {mask_url(url)}")
            try:
                process.kill()
            except Exception:
                pass
            try:
                await asyncio.wait_for(process.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except Exception:
                    pass
                try:
                    await process.wait()
                except Exception:
                    pass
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

    if output_path.exists() and _is_valid_downloaded_file(output_path):
        _enforce_expected_size(output_path, expected_size)
        output_path = _ensure_known_suffix(output_path)
        logger.info(f"Download curl concluído e validado: {output_path.name} ({output_path.stat().st_size / (2**20):.1f} MB)")
        return output_path

    try:
        if output_path.exists():
            output_path.unlink()
    except Exception:
        pass
    raise RuntimeError(f"Download curl não produziu um arquivo válido para {mask_url(url)}")


def _is_valid_downloaded_file(path: Path) -> bool:
    """
    Verifica se o arquivo baixado parece ser um pacote válido (não é HTML de
    página de espera/captcha, como o 1fichier/akirabox costumam retornar).
    """
    try:
        if not path.exists() or path.stat().st_size == 0:
            return False

        # Arquivos muito pequenos (menos de 1 KB) suspeitos
        if path.stat().st_size < 1024:
            return False

        # Lê bytes suficientes para comparar com "<!DOCTYPE" (9 bytes) e afins.
        with open(path, "rb") as f:
            header = f.read(512)
        probe = header.lstrip().lower()
        if probe.startswith((
            b"<!doctype", b"<html", b"<head", b"<body", b"<?xml",
            b"<script", b"<meta", b"{", b"[",
        )):
            return False

        # Extensão suspeita
        if path.suffix.lower() in (".html", ".htm"):
            return False

        return True
    except Exception:
        return False
