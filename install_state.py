"""Persistência de estado de instalações RPI para retomada após reinício do bot.

Salva em disco o estado de cada instalação em andamento (task_id do PS4, caminho
do .pkg, percentual, chat do Telegram, etc.) para que, se o bot for reiniciado
no meio de uma instalação, ele consiga consultar o PS4 e retomar o acompanhamento
de onde parou.

O estado é apagado automaticamente quando a instalação termina (sucesso ou
falha).
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

STATE_DIR = Path(__file__).resolve().parent / "logs"
STATE_FILE = STATE_DIR / "install_states.json"


@dataclass
class InstallState:
    task_id: int
    pkg_path: str
    pkg_name: str
    game_title: str
    chat_id: int
    user_id: int
    percent: int = 0
    started_at: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "InstallState":
        return cls(**data)


def _ensure_dir() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)


def _load_all() -> dict[str, InstallState]:
    _ensure_dir()
    if not STATE_FILE.exists():
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return {k: InstallState.from_dict(v) for k, v in raw.items()}
    except (json.JSONDecodeError, OSError, TypeError) as exc:
        logger.warning("Could not load install states: %s", exc)
        return {}


def _save_all(states: dict[str, InstallState]) -> None:
    _ensure_dir()
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(
                {k: v.to_dict() for k, v in states.items()},
                f,
                indent=2,
                ensure_ascii=False,
            )
    except OSError as exc:
        logger.warning("Could not save install states: %s", exc)


def save_state(state: InstallState) -> None:
    """Salva (ou atualiza) o estado de uma instalação."""
    states = _load_all()
    states[str(state.task_id)] = state
    _save_all(states)


def remove_state(task_id: int) -> None:
    """Remove o estado de uma instalação (chamado quando termina ou falha)."""
    states = _load_all()
    states.pop(str(task_id), None)
    _save_all(states)


def get_state(task_id: int) -> Optional[InstallState]:
    """Retorna o estado de uma instalação pelo task_id, ou None."""
    return _load_all().get(str(task_id))


def list_states() -> list[InstallState]:
    """Retorna todos os estados de instalação salvos."""
    return list(_load_all().values())


def update_percent(task_id: int, percent: int) -> None:
    """Atualiza apenas o percentual de uma instalação salva."""
    states = _load_all()
    key = str(task_id)
    if key in states:
        states[key].percent = percent
        _save_all(states)
