"""Fila FIFO de pedidos de jogos: um download por vez, com cancelamento."""
import asyncio
import itertools
import time
from dataclasses import dataclass, field
from typing import Optional

STATUS_WAITING = "na fila"
STATUS_RUNNING = "em andamento"


@dataclass
class Job:
    id: int
    user_id: int
    query: str
    status: str = STATUS_WAITING
    cancelled: bool = False
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    cancel_signal: asyncio.Event = field(default_factory=asyncio.Event, repr=False)


@dataclass(frozen=True)
class CancelResult:
    waiting_removed: int = 0
    running_cancelled: bool = False

    @property
    def nothing(self) -> bool:
        return self.waiting_removed == 0 and not self.running_cancelled


class JobQueue:
    """Controla a ordem dos pedidos; quem chama executa o trabalho entre
    `acquire` e `release`, e só um pedido por vez tem a vez."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._jobs: list[Job] = []
        self._ids = itertools.count(1)

    def add(self, user_id: int, query: str) -> Job:
        job = Job(id=next(self._ids), user_id=user_id, query=query)
        self._jobs.append(job)
        return job

    @property
    def running(self) -> Optional[Job]:
        return next((j for j in self._jobs if j.status == STATUS_RUNNING), None)

    def waiting(self) -> list[Job]:
        return [j for j in self._jobs if j.status == STATUS_WAITING and not j.cancelled]

    def jobs(self) -> list[Job]:
        """Pedido em andamento (se houver) seguido dos que aguardam, em ordem."""
        running = self.running
        return ([running] if running else []) + self.waiting()

    def position(self, job: Job) -> int:
        """Quantos pedidos estão à frente (0 = é a vez dele ou já está rodando)."""
        if job.status == STATUS_RUNNING:
            return 0
        waiting_before = [j for j in self.waiting() if j.id < job.id]
        return len(waiting_before) + (1 if self.running else 0)

    async def acquire(self, job: Job) -> bool:
        """Espera a vez. Devolve False se o pedido foi cancelado enquanto esperava."""
        waiter = asyncio.ensure_future(self._lock.acquire())
        canceller = asyncio.ensure_future(job.cancel_signal.wait())
        try:
            await asyncio.wait({waiter, canceller}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            waiter.cancel()
            if job in self._jobs:
                self._jobs.remove(job)
            raise
        finally:
            canceller.cancel()

        if job.cancelled:
            if waiter.done() and not waiter.cancelled():
                self._lock.release()
            else:
                waiter.cancel()
            if job in self._jobs:
                self._jobs.remove(job)
            return False

        job.status = STATUS_RUNNING
        job.started_at = time.time()
        return True

    def release(self, job: Job) -> None:
        """Libera a vez (chamar sempre que `acquire` devolveu True) e tira o pedido da fila."""
        if job in self._jobs:
            self._jobs.remove(job)
        if self._lock.locked() and job.status == STATUS_RUNNING:
            self._lock.release()

    def cancel_user(self, user_id: int) -> CancelResult:
        """Cancela os pedidos do usuário: remove os que aguardam e marca o em andamento."""
        removed = 0
        running = False
        for job in list(self._jobs):
            if job.user_id != user_id or job.cancelled:
                continue
            job.cancelled = True
            job.cancel_signal.set()
            if job.status == STATUS_RUNNING:
                running = True
            else:
                removed += 1
        return CancelResult(waiting_removed=removed, running_cancelled=running)
