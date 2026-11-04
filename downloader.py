import asyncio
import re
import os
import time
import logging
from pathlib import Path
from typing import Callable, Optional
from config import DOWNLOAD_DIR, ARIA2C_MAX_CONNECTIONS, ARIA2C_SPLIT

logger = logging.getLogger(__name__)

PROGRESS_REGEX = re.compile(r"\[#[a-f0-9]+\s+([^\s/]+)/([^\s(]+)\((\d+)%\)\s+.*?DL:([^\s]+)(?:\s+ETA:([^\s\]]+))?")


async def download_file(
    url: str,
    output_dir: Optional[Path] = None,
    custom_filename: Optional[str] = None,
    progress_callback: Optional[Callable[[int, str, str, str, str], asyncio.Future | None]] = None,
) -> Path:
    """
    Baixa um arquivo utilizando aria2c em múltiplos segmentos de alta velocidade.
    Notifica o progresso através de progress_callback(percent, speed, eta, downloaded, total).
    Retorna o Path do arquivo baixado.
    """
    target_dir = output_dir or DOWNLOAD_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        "aria2c",
        "-d", str(target_dir),
        "-x", str(ARIA2C_MAX_CONNECTIONS),
        "-s", str(ARIA2C_SPLIT),
        "-k", "1M",
        "--summary-interval=2",
        "--console-log-level=warn",
        "--file-allocation=none",
        "--allow-overwrite=true",
    ]

    if custom_filename:
        cmd.extend(["-o", custom_filename])

    cmd.append(url)

    logger.info(f"Iniciando download aria2c no diretório: {target_dir}")
    logger.info(f"Comando aria2c: {' '.join(cmd)}")
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT
    )

    last_update_time = 0
    final_filename = custom_filename

    while True:
        line = await process.stdout.readline()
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
                    cb_res = progress_callback(percent, speed, eta, downloaded, total)
                    if asyncio.iscoroutine(cb_res):
                        await cb_res
                except Exception as e:
                    logger.warning(f"Erro no callback de progresso: {e}")

    await process.wait()

    if process.returncode != 0:
        raise RuntimeError(f"O aria2c finalizou com código de erro {process.returncode}")

    if final_filename and Path(final_filename).exists():
        result = Path(final_filename)
        logger.info(f"Download concluído: {result.name} ({result.stat().st_size / (2**20):.1f} MB)")
        return result

    # Se não foi extraído do log, procura o arquivo mais recente criado no target_dir
    files = sorted(target_dir.glob("*"), key=lambda f: f.stat().st_mtime, reverse=True)
    if files:
        logger.info(f"Download concluído (arquivo inferido): {files[0].name}")
        return files[0]

    raise FileNotFoundError(f"Arquivo baixado não encontrado em {target_dir}")
