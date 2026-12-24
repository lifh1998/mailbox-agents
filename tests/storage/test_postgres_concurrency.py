"""临时 PostgreSQL 上的真实锁等待、跨线程事务隔离、抢占和连接中断。"""

import asyncio
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import psycopg

from core import AgentScopeSessionManager
from core.contracts.identity import conversation_key
from core.runtime.dispatch import WakeDispatcher
from tests.support.postgres import TestStorage, connect


class PostgreSQLConcurrencyTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "mailbox"
        self.db = self.enterContext(closing(TestStorage(self.path)))

    async def test_waiting_submit_does_not_block_timer_or_another_conversation(self):
        manager = AgentScopeSessionManager(
            self.db, lambda *_: self.fail("无需调用模型"), entry_name="Leader", retryable=lambda _: True,
        )
        self.addAsyncCleanup(manager.shutdown)
        locked = Event()

        def hold():
            with self.db.conversation_transaction("busy"):
                locked.set()
                self.db._db.execute("SELECT pg_sleep(0.35)")

        holder = asyncio.create_task(asyncio.to_thread(hold))
        self.assertTrue(await asyncio.to_thread(locked.wait, 2))
        blocked = asyncio.create_task(manager.submit("busy", "first", "one"))
        await asyncio.sleep(0.02)
        self.assertFalse(blocked.done())
        other = await manager.submit("free", "second", "two")
        self.assertEqual(other.session_id, "free")
        self.assertFalse(blocked.done())
        await holder
        first = await blocked
        self.assertEqual(first, await manager.submit("busy", "first", "one"))

    async def test_rollback_is_local_to_one_thread_and_claim_has_one_owner(self):
        entered, committed = Event(), Event()

        def rollback():
            with self.assertRaisesRegex(RuntimeError, "abort"):
                with self.db.conversation_transaction("A"):
                    self.db.enqueue_message("A", "abort", "id")
                    entered.set()
                    self.assertTrue(committed.wait(3))
                    raise RuntimeError("abort")

        def keep():
            self.assertTrue(entered.wait(3))
            job = self.db.enqueue_message("B", "keep", "id")
            committed.set()
            return job

        _, kept = await asyncio.gather(asyncio.to_thread(rollback), asyncio.to_thread(keep))
        self.assertIsNone(self.db.active_root("A"))
        self.assertEqual(self.db.pending_jobs(), [kept])
        peer = self.enterContext(closing(TestStorage(self.path)))
        claims = await asyncio.gather(*(asyncio.to_thread(store.claim_job, kept.job_id)
                                        for store in (self.db, peer, self.db, peer)))
        self.assertEqual(sum(job is not None for job in claims), 1)

    async def test_cancellation_waits_for_transaction_and_savepoint_rolls_back_locally(self):
        entered, release = Event(), Event()

        def transaction():
            with self.db.conversation_transaction("kept"):
                self.db.enqueue_message("kept", "ok", "id")
                with self.assertRaises(psycopg.errors.DivisionByZero):
                    with self.db._db.transaction():
                        self.db._db.execute("SELECT 1 / 0")
                entered.set()
                self.assertTrue(release.wait(3))

        pending = asyncio.create_task(self.db.run_sync(transaction))
        self.assertTrue(await asyncio.to_thread(entered.wait, 3))
        pending.cancel()
        await asyncio.sleep(0.01)
        self.assertFalse(pending.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertIsNotNone(self.db.active_root("kept"))

    async def test_shared_resources_serialize_one_user_only(self):
        database = self.db._database
        for resource in ("memory", "artifacts"):
            entered, release = Event(), Event()

            def hold():
                with database.transaction(conversation_key("alice", "a"), resource=resource):
                    entered.set()
                    self.assertTrue(release.wait(3))

            def write(user):
                with database.transaction(conversation_key(user, "b"), resource=resource):
                    pass

            holder = asyncio.create_task(database.run_sync(hold))
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            same_user = asyncio.create_task(database.run_sync(write, "alice"))
            try:
                await database.run_sync(write, "bob")
                self.assertFalse(same_user.done())
            finally:
                release.set()
                await asyncio.gather(holder, same_user)

    async def test_idle_connection_is_checked_before_reuse_and_close_stays_closed(self):
        pid = self.db._db.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]
        with connect(self.path) as other:
            other.execute("SELECT pg_terminate_backend(%s)", (pid,))
        await asyncio.sleep(0.05)
        row = self.db._db.execute("SELECT pg_backend_pid() AS pid, current_schema() AS name").fetchone()
        self.assertNotEqual(row["pid"], pid)
        self.assertEqual(row["name"], self.db.schema)
        self.db.close()
        self.assertFalse(self.db.healthcheck())

    async def test_broken_connection_is_replaced_without_replaying_a_write(self):
        with connect(self.path) as other:
            with self.assertRaises(psycopg.OperationalError):
                with self.db.conversation_transaction("broken"):
                    self.db.enqueue_message("broken", "discard", "id")
                    pid = self.db._db.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]
                    other.execute("SELECT pg_terminate_backend(%s)", (pid,))
                    self.db._db.execute("SELECT 1")
            self.assertTrue(self.db.healthcheck())
            self.assertIsNone(self.db.active_root("broken"))
            fresh = self.db.enqueue_message("ok", "ok", "id")
            self.assertEqual(self.db.pending_jobs(), [fresh])

    async def test_dispatch_pages_past_ineligible_head_without_unbounded_scan(self):
        for index in range(3):
            self.db.enqueue_message(f"room{index}", "message", "id")
        started = asyncio.Event()

        async def run(job):
            started.set()
            await asyncio.Event().wait()

        dispatcher = WakeDispatcher(self.db, run, lambda job: job.conversation_id == "room2", lambda _: True)
        self.addAsyncCleanup(dispatcher.shutdown)
        self.assertFalse(dispatcher.healthy)
        with patch.object(self.db, "pending_jobs", side_effect=AssertionError("不应读取整个队列")), \
                patch("core.runtime.dispatch.DISPATCH_BATCH_SIZE", 2):
            dispatcher.start()
            await asyncio.wait_for(started.wait(), 1.5)
        self.assertIsNotNone(dispatcher.active("room2"))
        self.assertTrue(dispatcher.healthy)
        with patch("core.runtime.dispatch.monotonic", return_value=dispatcher._last_scan + 31):
            self.assertFalse(dispatcher.healthy)
