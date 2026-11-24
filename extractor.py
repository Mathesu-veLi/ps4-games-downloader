import asyncio
import logging
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)


def _password_args(tool: str, pwd: str) -> List[str]:
    """Password argument for each tool.

    An empty -p makes unrar/7z ask for the password on the terminal and freeze the bot;
    without a password, unrar receives -p- and 7z is left without the option.
    """
    if pwd:
        return [f"-p{pwd}"]
    return ["-p-"] if tool == "unrar" else []


def _mask_password(cmd: List[str]) -> str:
    """Joins the command for the log hiding the password (-p<password>)."""
    return " ".join("-p***" if part.startswith("-p") and part != "-p-" else part for part in cmd)


async def extract_and_cleanup(file_path: Path, password: Optional[str] = None) -> List[Path]:
    """
    Checks whether the downloaded file is a .pkg or compressed archive (.rar, .zip, .7z).
    If compressed, extracts it with the provided (or default) password,
    deletes the compressed files to free disk space and returns the .pkg files found.
    """
    file_path = Path(file_path)
    if not file_path.exists():
        raise FileNotFoundError(f"File not found: {file_path}")

    # If it is already a direct PKG, no extraction needed
    if file_path.suffix.lower() == ".pkg":
        logger.info(f"The file {file_path.name} is already a direct .pkg.")
        return [file_path]

    extract_dir = file_path.parent
    pwd = password or ""
    logger.info(
        f"Starting extraction of {file_path.name} "
        f"({'with password' if pwd else 'without password'})"
    )

    # If RAR (including multi-part part01.rar / part1.rar)
    is_rar = any(ext in file_path.name.lower() for ext in [".rar", ".r00", ".r01"])
    success = False

    if is_rar:
        # Try first with unrar
        unrar_cmd = [
            "unrar",
            "x",
            *_password_args("unrar", pwd),
            "-o+",
            "-y",
            str(file_path),
            str(extract_dir) + "/"
        ]
        logger.info(f"Running unrar: {_mask_password(unrar_cmd)}")
        proc = await asyncio.create_subprocess_exec(*unrar_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate()
        if proc.returncode == 0:
            success = True
        else:
            logger.warning(f"unrar returned error ({proc.returncode}): {err.decode(errors='replace')}. Trying 7z...")

    # If not RAR or unrar failed, try with 7z
    if not success:
        seven_zip_cmd = [
            "7z",
            "x",
            *_password_args("7z", pwd),
            f"-o{extract_dir}",
            "-y",
            str(file_path)
        ]
        logger.info(f"Running 7z: {_mask_password(seven_zip_cmd)}")
        proc = await asyncio.create_subprocess_exec(*seven_zip_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate()
        if proc.returncode == 0:
            success = True
        else:
            raise RuntimeError(f"Extraction failure of {file_path.name}: {err.decode(errors='replace')}")

    # Locates all resulting PKGs
    pkg_files = sorted(extract_dir.glob("*.pkg"), key=lambda f: f.stat().st_mtime, reverse=True)
    if not pkg_files:
        raise FileNotFoundError(f"No .pkg file found after extracting {file_path.name}")

    logger.info(f"Extraction completed successfully! PKGs found: {[f.name for f in pkg_files]}")

    # Cleanup of compressed files to save disk space
    archive_patterns = ["*.rar", "*.zip", "*.7z", "*.r[0-9][0-9]"]
    for pat in archive_patterns:
        for arch_file in extract_dir.glob(pat):
            try:
                arch_file.unlink()
                logger.info(f"Compressed file removed to free space: {arch_file.name}")
            except Exception as e:
                logger.warning(f"Error removing temporary file {arch_file}: {e}")

    return pkg_files
