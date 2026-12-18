import asyncio
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from uuid import uuid4

from redis.asyncio import Redis

from config import RuntimeSettings
from core.adapters.bus.redis import RedisConversationBus, RedisWakeSignal
from core.adapters.sqlite import SQLiteStorage
from core.domain.jobs import JobConflict, JobStopped


class WorkerStorageTests(TestCase):
    def test_legacy_backlog_drains_one_root_at_a_time(self):
        with TemporaryDirectory() as folder, closing(SQLiteStorage(Path(folder) / "old.db")) as store:
            first = store.enqueue_message("same", "first", None)
            # 模拟旧版已经接受的第二个根任务。
            with closing(sqlite3.connect(store.path)) as db, db:
                db.executemany(
                    """INSERT INTO jobs (job_id, root_job_id, conversation_id, actor_session_key,
                                         kind, turn_id, input_json)
                       VALUES (?, 'legacy-root', 'same', ?, ?, ?, '{"text":"second"}')""",
                    [("legacy-root", None, "root", "r"), ("legacy-child", "same", "message", "m")],
                )
            second = store.get_job("legacy-child")
            self.assertIsNone(store.claim_job(second.job_id))
            job = store.claim_job(first.job_id)
            store.send_mail(job, "same::member", "Leader", "task", "assignment")
            store.finish_job(job, "succeeded")
            self.assertIsNone(store.claim_job(second.job_id))
            member = next(j for j in store.pending_jobs() if j.kind == "inbox")
            store.finish_job(store.claim_job(member.job_id), "succeeded")
            self.assertIsNotNone(store.claim_job(second.job_id))

    def test_identical_auto_requests_race_to_one_receipt(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "identical.db"
            ready = Barrier(2, timeout=5)

            def submit():
                with closing(SQLiteStorage(path)) as store:
                    ready.wait()
                    return store.enqueue_message("chat", "question", "request", "auto")

            with ThreadPoolExecutor(max_workers=2) as workers:
                first, second = [workers.submit(submit) for _ in range(2)]
                self.assertEqual(first.result(), second.result())
            with closing(SQLiteStorage(path)) as store:
                self.assertEqual(len(store.session_jobs("chat", roots=True)), 1)

    def test_different_modes_compete_for_one_root_across_connections(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "admission.sqlite3"
            ready = Barrier(2, timeout=5)

            def submit(mode):
                with closing(SQLiteStorage(path)) as store:
                    ready.wait()
                    try:
                        return store.enqueue_message("same", "question", mode, mode)
                    except JobConflict:
                        return None

            with ThreadPoolExecutor(max_workers=2) as workers:
                winner, = [job for job in workers.map(submit, ("react", "plan")) if job]
            with closing(SQLiteStorage(path)) as store:
                root, = store.session_jobs("same", roots=True)
                mode = root.payload["mode"]
                self.assertEqual(store.enqueue_message("same", "question", mode, mode), winner)
                with self.assertRaises(JobConflict):
                    store.enqueue_message("same", "question", mode, "auto")
                running = store.claim_job(winner.job_id)
                store.cancel_job(root)
                with self.assertRaises(JobConflict):
                    store.enqueue_message("same", "next", None)
                store.finish_job(running, "cancelled")
                self.assertIsNotNone(store.enqueue_message("same", "next", None))

    def test_workers_can_initialize_a_new_database_together(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "fresh.sqlite3"
            ready = Barrier(4, timeout=5)

            def initialize(index):
                ready.wait()
                with closing(SQLiteStorage(path)) as store:
                    store.enqueue_message(str(index), "question", None)

            with ThreadPoolExecutor(max_workers=4) as workers:
                list(workers.map(initialize, range(4)))
            with closing(SQLiteStorage(path)) as store:
                self.assertEqual(len(store.pending_jobs()), 4)

    def test_claim_is_exclusive_per_role_and_expired_owner_is_fenced(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "workers.sqlite3"
            with closing(SQLiteStorage(path)) as store:
                first = store.enqueue_message("same", "first", None)
                other = store.enqueue_message("other", "independent", None)
            barrier = Barrier(2, timeout=5)

            def claim(job):
                with closing(SQLiteStorage(path)) as store:
                    barrier.wait()
                    return store.claim_job(job.job_id)

            with ThreadPoolExecutor(max_workers=2) as workers:
                active, = [job for job in workers.map(claim, (first, first)) if job is not None]

            with closing(SQLiteStorage(path)) as standby:
                self.assertEqual(standby.recover_jobs(), [])
                self.assertIsNotNone(standby.claim_job(other.job_id))
                standby.recover_jobs(now=active.lease_until)
                replacement = standby.claim_job(active.job_id)
                self.assertEqual(replacement.attempts, active.attempts + 1)
                self.assertNotEqual(replacement.owner_id, active.owner_id)

    def test_replaced_owner_cannot_checkpoint_or_finish(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "workers.sqlite3"
            with closing(SQLiteStorage(path)) as owner, closing(SQLiteStorage(path)) as standby:
                job = owner.enqueue_message("same", "question", None)
                active = owner.claim_job(job.job_id)
                standby.recover_jobs(now=active.lease_until)
                self.assertIsNotNone(standby.claim_job(active.job_id))
                self.assertFalse(owner.finish_job(active, "succeeded"))
                with self.assertRaises(JobStopped):
                    owner.checkpoint_job(active, owner.load("same"))

    def test_multiple_workers_require_a_shared_bus(self):
        with self.assertRaisesRegex(ValueError, "Redis"):
            RuntimeSettings(bus="memory", workers=2)


@skipUnless(os.getenv("TEST_REDIS_URL"), "Set TEST_REDIS_URL for Redis integration tests")
class RedisBusTests(IsolatedAsyncioTestCase):
    async def test_two_clients_share_events_replay_and_wake(self):
        namespace = f"agent-demo-test:{uuid4().hex}"
        url = os.environ["TEST_REDIS_URL"]
        async with (
            Redis.from_url(url, decode_responses=True) as publisher,
            Redis.from_url(url, decode_responses=True) as subscriber,
        ):
            left = RedisConversationBus(publisher, namespace, "chat")
            right = RedisConversationBus(subscriber, namespace, "chat")
            async with asyncio.timeout(8), aclosing(right.listen("", lambda: {"ready": True})) as events:
                self.assertEqual((await anext(events))["type"], "snapshot")
                await left.emit("activity", {"step": 1})
                first = await anext(events)
                self.assertEqual(first["data"], {"step": 1})
                await left.emit("activity", {"step": 2})
                async with aclosing(right.listen(first["id"], dict)) as resumed:
                    self.assertEqual((await anext(resumed))["data"], {"step": 2})

            with self.assertRaises(TimeoutError):
                async with asyncio.timeout(0.05), aclosing(right.listen("", dict)) as events:
                    await anext(events)
                    await anext(events)

            wake = asyncio.Event()
            listener = asyncio.create_task(RedisWakeSignal(subscriber, namespace).listen(wake.set))
            try:
                async with asyncio.timeout(8):
                    signal = RedisWakeSignal(publisher, namespace)
                    while not wake.is_set():
                        await signal.publish()
                        await asyncio.sleep(0.02)
            finally:
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)
