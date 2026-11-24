"""FIFO queue of game requests: one download at a time, with cancellation."""
import asyncio
import itertools
import time
from dataclasses import dataclass, field
from typing import Optional

STATUS_WAITING = "waiting"
STATUS_RUNNING = "running"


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
    """Controls the order of requests; whoever calls executes the work between
    `acquire` and `release`, and only one request at a time has the turn."""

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
        """Request in progress (if any) followed by those waiting, in order."""
        running = self.running
        return ([running] if running else []) + self.waiting()

    def position(self, job: Job) -> int:
        """How many requests are ahead (0 = it is his turn or already running)."""
        if job.status == STATUS_RUNNING:
            return 0
        waiting_before = [j for j in self.waiting() if j.id < job.id]
        return len(waiting_before) + (1 if self.running else 0)

    async def acquire(self, job: Job) -> bool:
        """Waits for his turn. Returns False if the request was cancelled while waiting."""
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
        """Releases the turn (always call when `acquire` returned True) and removes the request from the queue."""
        if job in self._jobs:
            self._jobs.remove(job)
        if self._lock.locked() and job.status == STATUS_RUNNING:
            self._lock.release()

    def cancel_user(self, user_id: int) -> CancelResult:
        """Cancels the user's requests: removes those waiting and marks the one in progress."""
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
