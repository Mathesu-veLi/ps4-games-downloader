import asyncio
import hashlib
import logging
import os
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import unquote, urlparse, urlsplit

from config import ARIA2C_FILE_ALLOCATION, ARIA2C_MAX_CONNECTIONS, ARIA2C_SPLIT, DOWNLOAD_DIR

logger = logging.getLogger(__name__)


PROGRESS_REGEX = re.compile(r"\[#[a-f0-9]+\s+([^\s/]+)/([^\s(]+)\((\d+)%\)\s+.*?DL:([^\s]+)(?:\s+ETA:([^\s\]]+))?")

# aria2c reports the real refusal reason on a line like
# "errorCode=22 The response status is not successful. status=403"
# (on Portuguese systems the message comes out as "estado=403").
STATUS_REGEX = re.compile(r"(?:status|estado)=(\d{3})")

# Statuses indicating busy/rate-limiting server: the link is still good, just needs waiting.
_TRANSIENT_STATUSES = {429, 502, 503, 504}
_TRANSIENT_BACKOFF = 15.0  # seconds, multiplied by the attempt number
# Hosts whose gateway responds with a redirect to a signed CDN URL.
_GATEWAY_HOSTS = ("akirabox.",)
_CURL_PROGRESS_INTERVAL = 3.0  # seconds between curl progress notifications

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

# Filesystem types of NTFS volumes as the kernel reports them in /proc/mounts
# ("fuseblk" is what ntfs-3g shows; the in-kernel driver is "ntfs3").
_NTFS_FS_TYPES = frozenset({"ntfs", "ntfs3", "fuseblk"})
_FILE_ALLOCATIONS = frozenset({"none", "prealloc", "falloc", "trunc"})


class DownloadError(RuntimeError):
    """Download failure with the cause already identified (tool, code, and HTTP status)."""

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


# Characters that are control codes, path separators, or that Windows refuses in file
# names (the download disk is also read from Windows). Square brackets are valid on
# NTFS and stay as they are.
_UNSAFE_FILENAME_CHARS = re.compile(r'[\x00-\x1f/\\:*?"<>|]')


def _safe_filename(name: Optional[str]) -> Optional[str]:
    """Normalizes a filename from URL/header, without allowing paths or Windows-invalid characters."""
    if not name:
        return None
    name = Path(unquote(name)).name.strip()
    name = _UNSAFE_FILENAME_CHARS.sub("_", name)
    if len(name) > 180:
        stem, dot, ext = name.rpartition(".")
        name = (stem[:170] + dot + ext[:10]) if dot else name[:180]
    return name or None


def _filename_from_url(url: str) -> Optional[str]:
    """Extracts a useful filename from the URL path.

    URLs like ``.../folder/file`` or ``/archives/25671`` have no real
    filename; in those cases returns None so the caller can generate a temporary name.
    """
    name = _safe_filename(Path(unquote(urlparse(url).path)).name)
    if not name or name.lower() in {"file", "index.html", "download"}:
        return None
    if "." not in name:
        return None
    return name


def _fallback_filename(url: str) -> str:
    digest = hashlib.sha1(url.encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"download_{digest}.bin"


def _referer_for(url: str) -> str:
    """Plausible referer for servers that check the download origin."""
    host = urlparse(url).netloc.lower()
    if "akirabox" in host:
        return "https://akirabox.to/"
    if host:
        return f"{urlparse(url).scheme or 'https'}://{host}/"
    return "https://akirabox.to/"


def _sniff_suffix(path: Path) -> Optional[str]:
    """Discovers the real extension from content (PKG/RAR/7z/ZIP)."""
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
    """Renames an extensionless download to the extension detected in content."""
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
        logger.info(f"File renamed to detected extension: {new_path.name}")
        return new_path
    except OSError as e:
        logger.warning(f"Could not rename {path.name}: {e}")
        return path


def _is_1fichier_share_url(url: str) -> bool:
    """True only for shared 1fichier links (not for direct c-*.1fichier.com links)."""
    host = urlparse(url).netloc.lower()
    if host in {"1fichier.com", "www.1fichier.com"}:
        return True
    return host.endswith(".1fichier.com") and not host.startswith(("c-", "a-", "d-"))


class LinkExpiredError(DownloadError):
    """The server refused the link also for curl: it expired and needs to be re-resolved."""


class LinkDeadError(LinkExpiredError):
    """A freshly generated link answers 404/410: the file is gone, a new link will not help.

    Raised only before any byte is downloaded (the first contact with the server).
    A 404 in the middle of a download is still ``LinkExpiredError``: the token expired
    and a new link resumes from where it stopped.
    """


# Statuses that mean the file itself no longer exists, not that the token expired.
_GONE_STATUSES = (404, 410)


def _refused_link_error(probe_status: int) -> LinkExpiredError:
    """The error for a link that curl also could not open on first contact."""
    if probe_status in _GONE_STATUSES:
        return LinkDeadError(
            f"File no longer exists on the server (HTTP {probe_status} on a freshly generated link); "
            f"generating a new link will not help",
            tool="curl",
            http_status=probe_status,
        )
    return LinkExpiredError(
        f"Link refused also by curl (HTTP {probe_status}); a new link needs to be generated",
        tool="curl",
        http_status=probe_status,
    )


@dataclass(frozen=True)
class ProbeResult:
    """Server response to a test request made with curl."""

    status: int  # 0 = curl did not even receive a response
    final_url: str  # URL after following redirects
    total_size: Optional[int] = None

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def link_dead(self) -> bool:
        """Statuses meaning link expired or refused also for curl."""
        return self.status in (401, 403, 404, 410)


async def _probe_with_curl(
    url: str,
    referer: str,
    cookies: Optional[dict] = None,
    timeout: int = 45,
) -> ProbeResult:
    """Asks the server, curl only, what it responds to this link.

    curl aborts the GET as soon as it receives headers (--max-filesize 1), so
    no file body is downloaded. It serves to separate "the link died" from "the
    server refuses aria2c" and to discover the final URL after redirects.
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
        logger.warning(f"Curl probe failed: {e}")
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

    # With redirects there are several header blocks; the final response one counts.
    sizes = _CONTENT_RANGE_REGEX.findall(text) or _CONTENT_LENGTH_REGEX.findall(text)
    total_size = int(sizes[-1]) if sizes and int(sizes[-1]) > 0 else None
    return ProbeResult(status=status, final_url=final_url, total_size=total_size)


def mask_url(url: str) -> str:
    """Hides tokens from the URL (long path segments and the query) for log use.

    Akirabox links carry the access token in the path; the filename
    (with known extension) is kept so the log remains readable.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid url>"
    segments = parts.path.split("/")
    masked = []
    for segment in segments:
        is_file = Path(segment).suffix.lower() in _KNOWN_SUFFIXES
        masked.append("***" if _TOKEN_SEGMENT_REGEX.match(segment) and not is_file else segment)
    query = "?***" if parts.query else ""
    return f"{parts.scheme}://{parts.netloc}{'/'.join(masked)}{query}"


def _mask_urls_in_text(text: str) -> str:
    """Applies mask_url to every URL appearing in the text (e.g. aria2c output)."""
    return _URL_IN_TEXT_REGEX.sub(lambda m: mask_url(m.group(0)), text)


def _loggable_cmd(cmd: list[str]) -> str:
    """Command line without cookies and with masked URLs, suitable for logging."""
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
    """Checks the final size against what the server reported (when the probe obtained it).

    A file of a different size is truncated or corrupted: it is deleted so that
    the next run does not treat it as downloaded.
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
        f"Final size of {path.name} ({actual} bytes) differs from what the server "
        f"reported ({expected} bytes); the file was discarded",
        tool="aria2c",
    )


def format_size(num: float) -> str:
    """Formats bytes in aria2c style (e.g. 1.5GiB), for the progress callback."""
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
    """aria2c environment with messages in English, so the HTTP status is recognized."""
    return {**os.environ, "LC_ALL": "C", "LANGUAGE": "C"}


def _aria2_control_file(output_path: Path) -> Path:
    """.aria2 file that aria2c keeps while the download is incomplete.

    It is the reliable signal of resumable progress: the partial file is sparse and
    already appears almost at final size, so its size says nothing.
    """
    return output_path.with_name(output_path.name + ".aria2")



def _filesystem_type(path: Path, mounts_file: str = "/proc/self/mounts") -> Optional[str]:
    """Filesystem type of the mount that contains `path` (e.g. "ext4", "ntfs3").

    Picks the longest mount point that is a prefix of the resolved path.
    Returns None when it cannot be determined (no /proc/mounts, non-Linux...).
    """
    try:
        resolved = os.path.realpath(path)
        lines = Path(mounts_file).read_text(errors="replace").splitlines()
    except OSError:
        return None

    best_mount, best_type = "", None
    for line in lines:
        fields = line.split()
        if len(fields) < 3:
            continue
        # /proc/mounts escapes spaces in the mount point as \040
        mount_point = fields[1].replace("\\040", " ")
        inside = resolved == mount_point or resolved.startswith(mount_point.rstrip("/") + "/")
        if inside and len(mount_point) >= len(best_mount):
            best_mount, best_type = mount_point, fields[2]
    return best_type


def _is_ntfs_like(path: Path) -> bool:
    """True when `path` lives on an NTFS volume (in-kernel ntfs3 or FUSE ntfs-3g)."""
    return _filesystem_type(path) in _NTFS_FS_TYPES



def _pick_file_allocation(target_dir: Path) -> str:
    """Value for aria2c --file-allocation, from ARIA2C_FILE_ALLOCATION or the destination filesystem.

    "auto" avoids pre-allocation on NTFS: with ntfs3, fallocate(2) on files of tens of
    GB fails with EINVAL and leaves the inode unreadable. Elsewhere "falloc" keeps the
    file contiguous, which matters on a mechanical HD.
    """
    setting = ARIA2C_FILE_ALLOCATION
    if setting in _FILE_ALLOCATIONS:
        return setting
    if setting != "auto":
        logger.warning(f"Invalid ARIA2C_FILE_ALLOCATION={setting!r}; using 'auto'")
    return "none" if _is_ntfs_like(target_dir) else "falloc"

def _is_fallocate_failure(error_lines) -> bool:
    """True when aria2c reported that it could not pre-allocate the file (fallocate failed)."""
    return any("fallocate failed" in line.lower() for line in error_lines)


def _pick_piece_selector(target_dir: Path) -> str:
    """Value for aria2c --stream-piece-selector.

    On NTFS, writing far past the end of the initialized data forces the driver to
    extend it (zero-filling the gap), and ntfs3 fails at that with large files.
    "inorder" makes the connections download neighbouring pieces, so every write
    lands near the end of what is already written.
    """
    return "inorder" if _is_ntfs_like(target_dir) else "default"


async def _terminate_process(process: asyncio.subprocess.Process, grace: float = 5.0) -> None:
    """Stops a child process: SIGTERM first, SIGKILL only if it does not exit in `grace` seconds.

    aria2c handles SIGTERM by saving its .aria2 control file, so a stopped download
    can resume from where it left off; a plain SIGKILL leaves the file inconsistent.
    Does nothing if the process has already exited.
    """
    if process.returncode is not None:
        return
    try:
        process.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), timeout=grace)
        return
    except asyncio.TimeoutError:
        pass
    except asyncio.CancelledError:
        # Cancelled again while waiting: kill without waiting, so it is not left orphaned.
        try:
            process.kill()
        except ProcessLookupError:
            pass
        raise
    try:
        process.kill()
    except ProcessLookupError:
        return
    await process.wait()


def _build_aria2c_cmd(
    url: str,
    target_dir: Path,
    output_name: str,
    connections: int,
    split: int,
    referer: str,
    cookies: Optional[dict] = None,
    file_allocation: str = "falloc",
    piece_selector: str = "default",
) -> list[str]:
    """Builds the aria2c command line (multiple connections and resume)."""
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
        # "falloc" pre-allocates contiguous disk space: on a nearly full mechanical HD,
        # "none" writes in pieces and fragments the file. NTFS is the exception
        # (see _pick_file_allocation / _pick_piece_selector).
        f"--file-allocation={file_allocation}",
        f"--stream-piece-selector={piece_selector}",
        "--disk-cache=256M",  # groups disk writes (aria2c default is 16M); faster on HD
        "--allow-overwrite=true",
        "--auto-file-renaming=false",
        "--continue=true",  # resumes interrupted downloads from where it stopped
        "--max-tries=2",
        "--retry-wait=3",
        "--connect-timeout=30",
        "--timeout=60",
        f"--user-agent={USER_AGENT}",
        f"--referer={referer}",
        # By default aria2c announces "Accept: */*,application/metalink4+xml,..." and
        # "Want-Digest: SHA-512...", headers that no browser/curl sends and that
        # servers behind WAF refuse (status 403 -> aria2c exits with code 22).
        "--header=Accept: */*",
        "--header=Accept-Language: en-US,en;q=0.9",
        "--no-want-digest-header=true",
    ]
    # Session cookies (e.g. Turnstile) are passed as Cookie header
    # to aria2c and to the curl fallback.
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
    Downloads a file using aria2c (or curl when use_curl=True) in multiple segments.
    Notifies progress through progress_callback(percent, speed, eta, downloaded, total).
    Returns the Path of the downloaded file.
    If cancel_event is provided and is set, the download is interrupted.
    Session cookies (e.g. Akirabox with Turnstile) are sent as Cookie header
    to aria2c and to the curl fallback.

    Already resolved Akirabox direct links (with cookies) are downloaded with
    aria2c/curl (multiple connections, automatic resume, no "save as" dialog).
    There is no browser fallback: if the direct download fails,
    an exception is raised for the caller to resolve a new link.
    """
    target_dir = output_dir or DOWNLOAD_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    # Shared 1fichier links are handed to the
    # 1fichier-dl-cli engine (resolve + download in one step). Direct links
    # (c-*.1fichier.com) go through normal aria2c/curl.
    if _is_1fichier_share_url(url):
        import fichier_downloader

        return await fichier_downloader.download_1fichier_file(
            url=url,
            output_dir=target_dir,
            custom_filename=custom_filename,
            progress_callback=progress_callback,
            cancel_event=cancel_event,
        )

    if use_curl:
        return await _download_with_curl(
            url=url,
            output_dir=target_dir,
            custom_filename=custom_filename,
            cancel_event=cancel_event,
            cookies=cookies,
        )

    # Always downloads to a predictable name. The fallback "most recent file in
    # folder" could confuse an old .pkg (or an HTML "file") with the current download.
    output_name = (
        _safe_filename(custom_filename)
        or _filename_from_url(url)
        or _fallback_filename(url)
    )
    output_path = target_dir / output_name
    referer = _referer_for(url)

    # Uses config values if not overridden
    max_conn = connections if connections is not None else ARIA2C_MAX_CONNECTIONS
    max_split = split if split is not None else ARIA2C_SPLIT

    tool_name = "aria2c"
    last_error: Optional[Exception] = None
    original_host = urlparse(url).netloc.lower()
    current_url = url
    probed = False
    expected_size: Optional[int] = None  # size reported by the server (comes from the probe)

    # The Akirabox gateway responds with a redirect to a signed CDN URL. When it is
    # aria2c itself that follows that redirect, the CDN returns 403; the signed URL
    # obtained by curl works in aria2c. That is why curl resolves the redirect first and
    # aria2c starts directly on the CDN, with 8 connections, without wasting an attempt and a wait.
    if any(host in original_host for host in _GATEWAY_HOSTS):
        pre = await _probe_with_curl(url, referer, cookies)
        logger.info(
            f"Pre-resolution with curl: HTTP {pre.status or 'no response'}; "
            f"final URL: {mask_url(pre.final_url)}"
        )
        if pre.link_dead:
            raise _refused_link_error(pre.status)
        if pre.ok and pre.final_url != url:
            current_url = pre.final_url
            expected_size = pre.total_size

    file_allocation = _pick_file_allocation(target_dir)
    piece_selector = _pick_piece_selector(target_dir)
    logger.info(
        f"aria2c writing to {target_dir}: file-allocation={file_allocation}, "
        f"stream-piece-selector={piece_selector}"
    )

    max_attempts = max_retries + 1
    attempt = 0
    while attempt < max_attempts:
        attempt += 1
        if attempt > 1:
            logger.warning(
                f"Attempt {attempt}/{max_attempts} for {mask_url(url)} (previous error: {last_error})"
            )
            await asyncio.sleep(retry_delay)

        # Session cookies are valid only for the original host (they do not go to a CDN).
        same_host = urlparse(current_url).netloc.lower() == original_host
        cmd = _build_aria2c_cmd(
            current_url, target_dir, output_name, max_conn, max_split, referer,
            cookies if same_host else None,
            file_allocation=file_allocation,
            piece_selector=piece_selector,
        )
        logger.info(f"Starting aria2c download (attempt {attempt}) in directory: {target_dir}")
        logger.info(f"aria2c command: {_loggable_cmd(cmd)}")
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=_aria2_env(),
        )

        try:
            last_update_time = 0
            http_status: Optional[int] = None
            error_lines: deque[str] = deque(maxlen=6)

            while True:
                # Checks whether cancellation was requested
                if cancel_event is not None and cancel_event.is_set():
                    logger.warning(f"Cancellation detected for download of {mask_url(url)}")
                    await _terminate_process(process)
                    raise asyncio.CancelledError("Download canceled by the user")

                try:
                    line = await asyncio.wait_for(process.stdout.readline(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue

                if not line:
                    break

                line_str = line.decode("utf-8", errors="replace").strip()
                if not line_str:
                    continue

                # Only diagnostics; the final path is output_path defined with -o.
                if "[NOTICE] Download complete:" in line_str:
                    logger.info(f"aria2c: {line_str}")

                # Keeps the real reason of an eventual failure (HTTP status and error lines).
                status_match = STATUS_REGEX.search(line_str)
                if status_match:
                    http_status = int(status_match.group(1))
                if "[ERROR]" in line_str or "errorCode=" in line_str:
                    error_lines.append(line_str)

                # Progress parsing
                match = PROGRESS_REGEX.search(line_str)
                if match:
                    downloaded = match.group(1)
                    total = match.group(2)
                    percent = int(match.group(3))
                    speed = match.group(4)
                    eta = match.group(5) or "--"

                    current_time = time.monotonic()
                    # Throttle to not bombard Telegram (every 3 seconds or at 100%)
                    if progress_callback and (current_time - last_update_time >= 3.0 or percent == 100):
                        last_update_time = current_time
                        try:
                            cb_res = progress_callback(percent, speed, eta, downloaded, total, tool_name)
                            if asyncio.iscoroutine(cb_res):
                                await cb_res
                        except Exception as e:
                            logger.warning(f"Error in progress callback: {e}")

            await process.wait()
        finally:
            # Cancelled (or failed) while reading: never leave the child process orphaned.
            await _terminate_process(process)

        if process.returncode == 0 and output_path.exists() and _is_valid_downloaded_file(output_path):
            _enforce_expected_size(output_path, expected_size)
            output_path = _ensure_known_suffix(output_path)
            logger.info(
                f"Download completed and validated: {output_path.name} "
                f"({output_path.stat().st_size / (2**20):.1f} MB)"
            )
            return output_path

        if process.returncode == 0:
            # aria2c returned success, but the content is an error/wait page.
            last_error = RuntimeError(
                f"Downloaded file appears invalid (not a real package/file): {output_path.name}"
            )
            logger.warning(
                f"Download failed (attempt {attempt}): invalid file for {mask_url(url)}"
            )
            try:
                if output_path.exists():
                    output_path.unlink()
            except Exception:
                pass
            continue

        # Code 22 = the server responded with an unsuccessful HTTP status
        # (403, 404, 429, 5xx...); the real status comes from aria2c output.
        status_txt = f" (HTTP {http_status})" if http_status else ""
        last_error = DownloadError(
            f"aria2c finished with error code {process.returncode}{status_txt}",
            tool="aria2c",
            exit_code=process.returncode,
            http_status=http_status,
        )
        logger.warning(
            f"Download failed (attempt {attempt}): code {process.returncode}"
            f"{status_txt} for {mask_url(url)}"
        )
        for error_line in error_lines:
            logger.warning(f"aria2c: {_mask_urls_in_text(error_line)}")

        # The filesystem refused to pre-allocate (e.g. fallocate on ntfs3 -> EINVAL).
        # Nothing was downloaded yet, so drop the half-created file and try again without
        # pre-allocation; repeating the same command would fail the same way.
        if file_allocation != "none" and _is_fallocate_failure(error_lines):
            logger.warning("fallocate failed; retrying without pre-allocation (--file-allocation=none)")
            file_allocation, piece_selector = "none", "inorder"
            for leftover in (output_path, _aria2_control_file(output_path)):
                try:
                    leftover.unlink(missing_ok=True)
                except OSError:
                    pass
            max_attempts += 1  # changing the allocation does not spend an attempt
            continue

        # There is resumable progress: the problem is not the first contact with the server.
        # If the server started refusing (token expired mid-download), a new
        # link continues from where it left off, since the filename is the same; otherwise it retries.
        if _aria2_control_file(output_path).exists():
            if http_status in (401, 403, 404, 410):
                raise LinkExpiredError(
                    f"Link expired during download (HTTP {http_status}); "
                    f"a new link resumes from where it left off",
                    tool="aria2c",
                    exit_code=process.returncode,
                    http_status=http_status,
                )
            continue

        # Busy or rate-limiting server: wait and repeat the same link.
        if http_status in _TRANSIENT_STATUSES:
            wait = _TRANSIENT_BACKOFF * attempt
            logger.warning(f"HTTP {http_status}: busy server; waiting {wait:.0f}s to repeat the same link")
            await asyncio.sleep(wait)
            continue

        # First failure: asks the server, with curl, what it responds to this link.
        # This separates "the link died" from "the server refuses aria2c" (the link works
        # for curl) and reveals the final URL after redirects.
        if not probed:
            probed = True
            probe = await _probe_with_curl(url, referer, cookies)
            logger.info(
                f"Curl probe: HTTP {probe.status or 'no response'}; "
                f"final URL: {mask_url(probe.final_url)}"
            )
            expected_size = probe.total_size
            if probe.link_dead:
                raise _refused_link_error(probe.status)
            if probe.ok and probe.final_url != current_url:
                logger.info("curl reached the file; retrying aria2c on the final redirect URL.")
                current_url = probe.final_url
                max_attempts += 1  # changing URL does not spend an attempt
                continue
            break

    # Last resort: curl (1 connection, with resume). Only gets here when the probe showed
    # that the link works for curl but not for aria2c (or the server stayed busy).
    # If aria2c left progress (.aria2), curl cannot continue on top of its
    # sparse file: the error bubbles up and the next run resumes with aria2c.
    if _aria2_control_file(output_path).exists():
        raise last_error if last_error is not None else DownloadError(
            f"Incomplete download of {output_path.name}; resume with aria2c"
        )
    logger.warning(f"aria2c could not download {output_name}; trying curl (1 connection, with resume)...")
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
        logger.error(f"Curl fallback also failed: {curl_error}")
        if last_error is not None:
            raise last_error from curl_error
        raise DownloadError(
            f"Download could not produce a valid file for {mask_url(url)}", tool="curl"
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
    Downloads a file using curl as fallback when aria2c fails.
    curl can download from Akirabox even when aria2c gets 403.
    Session cookies (e.g. Turnstile) are passed via --cookie when provided.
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
        "-sS",  # without the progress meter (uses \r and bursts readline); errors continue
        "-L",  # follows redirects
        "--fail",  # does not save HTTP error page (404/403) as if it were the file
        "--connect-timeout", "30",
        "--max-time", "86400",  # 24h max
        "--retry", "3",
        "--retry-delay", "10",
        "-A", USER_AGENT,
        "-e", _referer_for(url),
    ]
    # Passes session cookies (e.g. Turnstile) to curl.
    if cookies:
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
        cmd.extend(["--cookie", cookie_str])
    cmd.extend(["-o", str(output_path)])
    # -C - only makes sense when a partial file already exists to continue.
    if output_path.exists() and output_path.stat().st_size > 0:
        cmd.extend(["-C", "-"])
    cmd.append(url)

    logger.info(f"Starting curl download (fallback) in directory: {target_dir}")
    logger.info(f"Curl command: {' '.join(cmd[:6])} ... {mask_url(url)}")

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT
    )

    try:
        # curl does not print readable progress: it is measured by the file size on disk.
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
                    logger.warning(f"Error in progress callback: {e}")

            if cancel_event is not None and cancel_event.is_set():
                logger.warning(f"Cancellation detected for curl download of {mask_url(url)}")
                await _terminate_process(process)
                raise asyncio.CancelledError("Download canceled by the user")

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
    finally:
        # Cancelled (or failed) while reading: never leave the child process orphaned.
        await _terminate_process(process)

    if process.returncode != 0:
        raise RuntimeError(f"curl finished with error code {process.returncode}")

    if output_path.exists() and _is_valid_downloaded_file(output_path):
        _enforce_expected_size(output_path, expected_size)
        output_path = _ensure_known_suffix(output_path)
        logger.info(f"curl download completed and validated: {output_path.name} ({output_path.stat().st_size / (2**20):.1f} MB)")
        return output_path

    try:
        if output_path.exists():
            output_path.unlink()
    except Exception:
        pass
    raise RuntimeError(f"curl download did not produce a valid file for {mask_url(url)}")


def _is_valid_downloaded_file(path: Path) -> bool:
    """
    Checks whether the downloaded file appears to be a valid package (not HTML from a
    wait/captcha page, as 1fichier/akirabox often return).
    """
    try:
        if not path.exists() or path.stat().st_size == 0:
            return False

        # Files too small (less than 1 KB) are suspicious
        if path.stat().st_size < 1024:
            return False

        # Reads enough bytes to compare with "<!DOCTYPE" (9 bytes) and the like.
        with open(path, "rb") as f:
            header = f.read(512)
        probe = header.lstrip().lower()
        if probe.startswith((
            b"<!doctype", b"<html", b"<head", b"<body", b"<?xml",
            b"<script", b"<meta", b"{", b"[",
        )):
            return False

        # Suspicious extension
        if path.suffix.lower() in (".html", ".htm"):
            return False

        return True
    except Exception:
        return False
