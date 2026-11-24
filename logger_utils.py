import json
import logging
import re
import shutil
import threading
import traceback
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import config

LOGS_DIR = Path(getattr(config, "LOGS_DIR", config.BASE_DIR / "logs"))
LOGS_DIR.mkdir(parents=True, exist_ok=True)

# Prevent Telegram bot tokens from leaking into logs (e.g. httpx URLs).
_TELEGRAM_TOKEN_RE = re.compile(r"(bot\d+:)[A-Za-z0-9_-]+")


def _redact_secrets(text: str) -> str:
    return _TELEGRAM_TOKEN_RE.sub(r"\1***", text)

# Active logger in the context of the current task/request. The ContextVar allows
# multiple simultaneous Telegram requests to keep separate logs.
_ACTIVE_LOGGER: ContextVar[Optional["GameLogger"]] = ContextVar(
    "active_game_logger", default=None
)
_CAPTURE_HANDLER_INSTALLED = False


def _format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}min {seconds}s"
    if minutes:
        return f"{minutes}min {seconds}s"
    return f"{seconds}s"


class _GameLogCapture(logging.Handler):
    """
    Forwards everything that goes through the `logging` module (catalog, llm_parser,
    downloader, extractor, resolver, ps4_installer...) to the active GameLogger.
    """

    def emit(self, record: logging.LogRecord) -> None:
        game_logger = _ACTIVE_LOGGER.get()
        if game_logger is None:
            return
        try:
            message = record.getMessage()
            if record.exc_info:
                message += "\n" + "".join(traceback.format_exception(*record.exc_info))
            game_logger.log(
                message,
                section=record.name,
                level=record.levelname,
            )
        except Exception:
            # Never let a logging failure bring down the application.
            pass


def _install_capture_handler() -> None:
    global _CAPTURE_HANDLER_INSTALLED
    if _CAPTURE_HANDLER_INSTALLED:
        return

    root = logging.getLogger()
    if not any(isinstance(handler, _GameLogCapture) for handler in root.handlers):
        root.addHandler(_GameLogCapture())
    _CAPTURE_HANDLER_INSTALLED = True


class GameLogger:
    """
    Generates a detailed and structured log file for each game request.
    The log is intended for human and AI agent inspection, containing execution
    context, system commands, LLM responses, module log lines and full stacktraces.

    Recommended usage:

        with GameLogger("Bloodborne", user_info="CLI") as glog:
            glog.section("Catalog search")
            glog.log("Searching...")

    While GameLogger is active, all `logging` calls from the
    application are also automatically recorded in this file.
    """

    def __init__(self, query: str, user_info: str = "CLI / Unknown"):
        self.query = query
        self.user_info = user_info
        self.started_at = datetime.now()
        self.finished_at: Optional[datetime] = None

        safe_query = "".join(c if c.isalnum() else "-" for c in query.strip()).strip("-")
        safe_query = re.sub(r"-+", "-", safe_query) or "game"
        timestamp = self.started_at.strftime("%d-%m-%Y-%H-%M-%S")
        self.filename = f"{safe_query}-{timestamp}.log"
        self.filepath = LOGS_DIR / self.filename

        # Avoid overwriting logs when two identical requests arrive in the same second.
        suffix = 1
        while self.filepath.exists():
            self.filename = f"{safe_query}-{timestamp}-{suffix}.log"
            self.filepath = LOGS_DIR / self.filename
            suffix += 1

        self._lock = threading.Lock()
        self._closed = False
        self._token = None
        self._device_file = open(self.filepath, "w", encoding="utf-8")

        self._write(self._build_header())
        self._activate()

    @classmethod
    def resume(cls, filepath: str | Path, user_info: str = "Resumed") -> "GameLogger":
        """
        Reopens an existing log in append mode. Used when a pending
        installation is resumed after the PS4 is turned on.
        """
        instance = cls.__new__(cls)
        instance.query = ""
        instance.user_info = user_info
        instance.started_at = datetime.now()
        instance.finished_at = None
        instance.filepath = Path(filepath)
        instance.filename = instance.filepath.name
        instance._lock = threading.Lock()
        instance._closed = False
        instance._token = None
        instance._device_file = open(instance.filepath, "a", encoding="utf-8")
        instance.section(f"RESUMING LOG - {user_info}")
        instance._activate()
        return instance

    # ------------------------------------------------------------------
    # Header / lifecycle
    # ------------------------------------------------------------------
    def _build_header(self) -> str:
        try:
            total, used, free = shutil.disk_usage(config.DOWNLOAD_DIR)
            free_gb = free // (2**30)
            total_gb = total // (2**30)
            disk_info = f"{free_gb} GB free of {total_gb} GB"
        except Exception:
            disk_info = "Not available"

        header = [
            "=" * 70,
            "PS4 GAMES DOWNLOADER - EXECUTION LOG",
            f"File: {self.filename}",
            f"Date/Time: {self.started_at.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Requester: {self.user_info}",
            f"Requested Search: '{self.query}'",
            "-" * 70,
            "ENVIRONMENT CONTEXT:",
            f"• Target Console: {config.PS4_MODEL.value} (FW {config.PS4_FIRMWARE} - {config.PS4_HEN_VERSION})",
            f"• Network: PS4 at {config.PS4_IP}:{config.PS4_PORT} | PC Host at {config.PC_IP}",
            f"• LLM Provider: {config.LLM_PROVIDER} (Model: {config.LLM_MODEL})",
            f"• Preference: language {config.PREFERRED_LANGUAGE} | regions {' > '.join(r.value for r in config.PREFERRED_REGIONS)}",
            f"• Destination Folder: {config.DOWNLOAD_DIR} ({disk_info})",
            "• Catalog Site: https://dlpsgame.com",
            f"• Logs Directory: {LOGS_DIR}",
            "=" * 70,
            "",
        ]
        return "\n".join(header)

    def _activate(self) -> None:
        _install_capture_handler()
        self._token = _ACTIVE_LOGGER.set(self)

    def __enter__(self) -> "GameLogger":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc is not None:
            self.log_error("execution", exc, tb=tb)
        self.finish(status="FAILED" if exc is not None else "DONE")
        return False

    def finish(self, status: str = "DONE", summary: Optional[str] = None) -> None:
        """Closes the log with a summary and total execution time."""
        if self._closed:
            return

        self.finished_at = datetime.now()
        elapsed = (self.finished_at - self.started_at).total_seconds()
        lines = [
            "",
            "-" * 70,
            f"FINAL RESULT: {status}",
            f"Finished at: {self.finished_at.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Total time: {_format_duration(elapsed)}",
        ]
        if summary:
            lines.append(f"Summary: {summary}")
        lines.append(f"File: {self.filepath}")
        lines.append("=" * 70)
        lines.append("")
        self._write("\n".join(lines))

        if self._token is not None:
            try:
                _ACTIVE_LOGGER.reset(self._token)
            except ValueError:
                # Context different from the one that activated the logger (e.g. late callback).
                pass
            self._token = None

        with self._lock:
            if not self._device_file.closed:
                self._device_file.close()
        self._closed = True

    def close(self) -> None:
        """Alias compatible with `finish()`."""
        self.finish()

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------
    def _write(self, text: str) -> None:
        text = _redact_secrets(text)
        with self._lock:
            if self._device_file.closed:
                return
            self._device_file.write(text)
            if not text.endswith("\n"):
                self._device_file.write("\n")
            self._device_file.flush()

    def _timestamp(self) -> str:
        return datetime.now().strftime("%H:%M:%S")

    def log(self, message: Any, section: str = "INFO", level: str = "") -> None:
        """Writes a log line. Compatible with `glog.log("message")`."""
        if self._closed:
            return

        section_tag = f"[{str(section).upper()}]"
        level_tag = f" [{level.upper()}]" if level else ""
        message_str = str(message)
        lines = message_str.splitlines() or [""]
        entry = f"[{self._timestamp()}] {section_tag}{level_tag} {lines[0]}\n"
        for line in lines[1:]:
            entry += f"    {line}\n"
        self._write(entry)

    def section(self, title: str) -> None:
        """Creates a visual separator for a process stage."""
        self._write(
            f"\n[{self._timestamp()}] {'=' * 58}\n"
            f"[{self._timestamp()}] STAGE: {title}\n"
            f"[{self._timestamp()}] {'=' * 58}\n"
        )

    def log_json(self, title: str, data: Any, section: str = "JSON") -> None:
        """Writes an indented JSON structure (dict, list or Pydantic model)."""
        if hasattr(data, "model_dump"):
            data = data.model_dump()
        formatted = json.dumps(data, indent=2, ensure_ascii=False, default=str)
        self.log(f"{title}:\n{formatted}", section=section)

    def log_command(self, command: Any, cwd: Optional[Path] = None) -> None:
        """Records a system command that will be executed."""
        if isinstance(command, (list, tuple)):
            command = " ".join(str(part) for part in command)
        location = f" (cwd: {cwd})" if cwd else ""
        self.log(f"{command}{location}", section="command")

    def log_llm_exchange(
        self,
        provider: str,
        model: str,
        prompt_chars: int,
        response: str,
        duration_ms: Optional[float] = None,
    ) -> None:
        """Records the raw LLM response and the size of the prompt sent.

        The prompt text is not recorded: the fixed instructions only pollute the log and the
        candidate posts are already recorded, formatted, at the analysis stage.
        """
        duration = f" in {duration_ms:.0f} ms" if duration_ms is not None else ""
        self.section(f"LLM: {provider} / {model}{duration}")
        self.log(f"Prompt sent: {prompt_chars} characters (text omitted)", section="llm-prompt")
        self.log(f"Response received ({len(response)} characters):", section="llm-response")
        self._write(response.rstrip() + "\n")

    def log_error(
        self,
        section: str,
        exc: Optional[BaseException] = None,
        tb: Optional[Any] = None,
    ) -> None:
        """Records an error with full stacktrace."""
        if self._closed:
            return

        if exc is not None:
            if tb is not None:
                stack = "".join(traceback.format_exception(type(exc), exc, tb))
            else:
                stack = "".join(
                    traceback.format_exception(type(exc), exc, exc.__traceback__)
                )
            error_text = str(exc)
        else:
            stack = traceback.format_exc()
            error_text = "Error captured (see stacktrace)"

        entry = (
            "\n" + "!" * 70 + "\n"
            f"[{self._timestamp()}] [ERROR IN {str(section).upper()}]: {error_text}\n"
            f"FULL STACKTRACE:\n{stack}"
            + "!" * 70 + "\n\n"
        )
        self._write(entry)


def get_active_logger() -> Optional[GameLogger]:
    """Returns the active GameLogger in the current context, if any."""
    return _ACTIVE_LOGGER.get()


def log_event(message: str, section: str = "INFO") -> None:
    """Shortcut to log in the active GameLogger without having to pass it forward."""
    game_logger = get_active_logger()
    if game_logger is not None:
        game_logger.log(message, section=section)


def log_llm_exchange(
    provider: str,
    model: str,
    prompt_chars: int,
    response: str,
    duration_ms: Optional[float] = None,
) -> None:
    """Shortcut to record an LLM interaction in the active log."""
    game_logger = get_active_logger()
    if game_logger is not None:
        game_logger.log_llm_exchange(
            provider=provider,
            model=model,
            prompt_chars=prompt_chars,
            response=response,
            duration_ms=duration_ms,
        )
