import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from job_queue import STATUS_RUNNING, STATUS_WAITING, JobQueue  # noqa: E402


class JobQueueTest(unittest.IsolatedAsyncioTestCase):
    async def test_primeiro_pedido_roda_na_hora(self):
        queue = JobQueue()
        job = queue.add(1, "Bloodborne")
        self.assertEqual(queue.position(job), 0)
        self.assertTrue(await queue.acquire(job))
        self.assertEqual(job.status, STATUS_RUNNING)
        self.assertIs(queue.running, job)
        queue.release(job)
        self.assertEqual(queue.jobs(), [])

    async def test_pedidos_seguem_a_ordem_de_chegada(self):
        queue = JobQueue()
        order: list[str] = []

        async def work(job, label):
            if await queue.acquire(job):
                order.append(label)
                await asyncio.sleep(0)
                queue.release(job)

        a, b, c = queue.add(1, "A"), queue.add(2, "B"), queue.add(1, "C")
        self.assertEqual([queue.position(j) for j in (a, b, c)], [0, 1, 2])
        await asyncio.gather(work(a, "A"), work(b, "B"), work(c, "C"))
        self.assertEqual(order, ["A", "B", "C"])

    async def test_posicao_conta_o_pedido_em_andamento(self):
        queue = JobQueue()
        a, b = queue.add(1, "A"), queue.add(1, "B")
        await queue.acquire(a)
        self.assertEqual(queue.position(b), 1)
        self.assertEqual([j.status for j in queue.jobs()], [STATUS_RUNNING, STATUS_WAITING])
        queue.release(a)
        self.assertEqual(queue.position(b), 0)

    async def test_cancelar_remove_pedidos_em_espera_na_hora(self):
        queue = JobQueue()
        a, b = queue.add(1, "A"), queue.add(2, "B")
        await queue.acquire(a)
        waiting = asyncio.create_task(queue.acquire(b))
        await asyncio.sleep(0)
        result = queue.cancel_user(2)
        self.assertEqual(result.waiting_removed, 1)
        self.assertFalse(result.running_cancelled)
        self.assertFalse(await asyncio.wait_for(waiting, timeout=1))
        self.assertEqual(queue.jobs(), [a])
        queue.release(a)

    async def test_cancelar_pedido_em_andamento_so_marca(self):
        queue = JobQueue()
        a = queue.add(1, "A")
        await queue.acquire(a)
        result = queue.cancel_user(1)
        self.assertTrue(result.running_cancelled)
        self.assertTrue(a.cancelled)
        self.assertTrue(a.cancel_signal.is_set())
        queue.release(a)

    async def test_cancelar_sem_pedidos_nao_faz_nada(self):
        queue = JobQueue()
        queue.add(1, "A")
        self.assertTrue(queue.cancel_user(99).nothing)

    async def test_cancelamento_nao_trava_os_proximos(self):
        queue = JobQueue()
        a, b, c = queue.add(1, "A"), queue.add(2, "B"), queue.add(3, "C")
        await queue.acquire(a)
        tb = asyncio.create_task(queue.acquire(b))
        tc = asyncio.create_task(queue.acquire(c))
        await asyncio.sleep(0)
        queue.cancel_user(2)
        self.assertFalse(await asyncio.wait_for(tb, timeout=1))
        queue.release(a)
        self.assertTrue(await asyncio.wait_for(tc, timeout=1))
        queue.release(c)


if __name__ == "__main__":
    unittest.main()
