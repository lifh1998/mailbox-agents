"""真实临时 SQLite 和受限目录上的结果授权、回收与执行权回归。"""

import asyncio
import os
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from time import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from agentscope.state import AgentState

from core.adapters.artifacts import LocalArtifactBackend
from core.adapters.sqlite import SQLiteStorage
from core.domain.artifacts import MAX_ATTACHMENTS, ArtifactError, without_attachments
from core.domain.identity import member_key
from core.domain.jobs import JobStopped


class ArtifactStoreTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "team.sqlite3"
        self.folder = self.path.with_name(self.path.name + ".artifacts")
        self.store = SQLiteStorage(self.path, artifact_read_limit=2)
        self.addCleanup(self.store.close)
        self.results = self.store.artifacts
        self.leader = self.start("room")

    def start(self, room):
        job = self.store.enqueue_message(room, "query", None)
        return self.store.claim_job(job.job_id)

    def receive(self, job):
        mail = self.store.unread_mail(job)
        self.assertTrue(mail)
        self.store.bind_input(job, AgentState(session_id=job.actor_session_key), [seq for seq, _ in mail])

    async def test_concurrent_replay_is_idempotent_and_restores_from_disk(self):
        self.assertFalse(self.folder.exists())
        text = "物料\r\n" * 20480 + "尾行"
        args = self.leader, "reply", "call", "lookup"
        first, second = await asyncio.gather(*(self.results.save(*args, text) for _ in range(2)))
        self.assertEqual(first, second)
        self.assertEqual(first.size_bytes, len(text.encode("utf-8")))
        self.assertEqual(len(list(self.folder.iterdir())), 1)
        self.assertEqual(await self.results.save(*args, text), first)
        with self.assertRaises(ArtifactError):
            await self.results.save(*args, "changed")
        self.store.finish_job(self.leader, "succeeded")
        self.store.close()
        with closing(SQLiteStorage(self.path)) as reopened:
            next_job = reopened.enqueue_message("room", "filter", None)
            self.assertEqual(reopened.artifacts.visible(next_job), [first])
            self.assertEqual(await reopened.artifacts.aread(next_job, first.result_id), text)

    async def test_explicit_transfer_requires_ack_and_survives_new_root(self):
        editor = member_key("room", "Editor")
        self.store.send_mail(self.leader, editor, "Leader", "inspect", "first")
        self.store.finish_job(self.leader, "succeeded")
        worker = self.store.claim_job(self.store.pending_jobs()[0].job_id)
        self.receive(worker)
        item = await self.results.save(worker, "reply", "call", "lookup", "sensitive notes")
        rid = item.result_id
        other = self.start("unrelated")
        self.assertEqual(self.results.visible(other), [])
        with self.assertRaises(ArtifactError):
            self.results.get(other, rid)
        with self.assertRaises(ArtifactError):
            self.store.send_mail(other, member_key("unrelated", "X"), "Leader", "read", "x", attachments=[rid])
        self.assertFalse(self.store.has_delivery(other, "x"))
        with self.assertRaises(ArtifactError):
            self.store.send_mail(worker, "unrelated", "Editor", "read", "x", attachments=[rid])
        self.store.send_mail(worker, "room", "Editor", "done", "report:a", final_delivery=True, attachments=[rid])
        self.store.finish_job(worker, "succeeded")
        agent = self.store.claim_job(self.store.pending_jobs()[0].job_id)
        self.assertEqual(agent.payload["attachments"], [rid])
        with self.assertRaises(ArtifactError):
            self.results.read(agent, rid)
        self.receive(agent)
        self.assertEqual(self.results.read(agent, rid), "sensitive notes")
        self.assertEqual(without_attachments(self.store.received_mail(agent)[0].hint), "done")
        self.store.finish_job(agent, "succeeded")
        followup = self.start("room")
        self.assertEqual(self.results.visible(followup), [item])
        for dest, files in (("Reader", [rid]), ("Uninvited", None)):
            self.store.send_mail(followup, member_key("room", dest), "Leader", rid, dest, attachments=files)
        self.store.finish_job(followup, "succeeded")
        for work in self.store.pending_jobs():
            current = self.store.claim_job(work.job_id)
            self.receive(current)
            expected = [item] if current.member_name == "Reader" else []
            self.assertEqual(self.results.visible(current), expected)

    async def test_failed_delivery_cannot_grant_access(self):
        item = await self.results.save(self.leader, "reply", "call", "lookup", "data")
        dest = member_key("room", "Editor")
        send = self.store.send_mail
        with patch.object(self.store.history, "record", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            send(self.leader, dest, "Leader", "read", "same", attachments=[item.result_id])
        self.assertFalse(self.store.has_delivery(self.leader, "same"))
        send(self.leader, dest, "Leader", "read", "same")
        self.assertFalse(send(self.leader, dest, "Leader", "read", "same", attachments=[item.result_id]))
        job = self.store.claim_job(self.store.pending_jobs()[0].job_id)
        self.receive(job)
        self.assertEqual(self.results.visible(job), [])

    async def test_trailing_colon_in_session_id_preserves_local_scope(self):
        owner = self.start("room:")
        item = await self.results.save(owner, "r", "c", "lookup", "scoped")
        for invalid in ("room", member_key("room", "Reader"), member_key("room:", "")):
            with self.assertRaises(ArtifactError):
                self.store.send_mail(owner, invalid, "Leader", "inspect", "bad", attachments=[item.result_id])
        self.store.send_mail(owner, member_key("room:", "Reader"), "Leader", "inspect", "first",
                             attachments=[item.result_id])
        self.store.finish_job(owner, "succeeded")
        reader = self.store.claim_job(self.store.pending_jobs()[0].job_id)
        self.receive(reader)
        self.assertEqual(self.results.read(reader, item.result_id), "scoped")
        with self.assertRaises(ArtifactError):
            self.results.read(self.leader, item.result_id)

    async def test_cleanup_refuses_nested_transactions_before_touching_files(self):
        item = await self.results.save(self.leader, "r", "c", "lookup", "retained")
        self.store.finish_job(self.leader, "succeeded")
        with self.assertRaises(ArtifactError), self.store.transaction():
            await self.results.cleanup(now=item.expires_at + 1)
        self.assertEqual(self.results.read(self.leader, item.result_id), "retained")

    async def test_concurrent_delete_retries_only_transient_permission_failures(self):
        backend = self.results._backend
        pending = PermissionError("deletion pending")
        pending.winerror = 5
        with patch.object(backend, "delete", side_effect=[pending, FileNotFoundError()]) as delete:
            self.assertFalse(await self.results._discard("res_" + "a" * 32))
            self.assertEqual(delete.call_count, 2)
        with patch.object(backend, "delete", side_effect=PermissionError("denied")) as delete:
            with self.assertRaises(PermissionError):
                await self.results._discard("res_" + "a" * 32)
            self.assertEqual(delete.call_count, 1)

    async def test_two_workers_can_clean_the_same_orphan(self):
        scanned = Barrier(2, timeout=5)

        class StrictFiles(LocalArtifactBackend):
            def candidates(self, before):
                keys = list(super().candidates(before))
                scanned.wait()  # 两个连接先发现同一个孤儿，随后各自尝试删除。
                return keys

            def delete(self, result_id):
                self._path(result_id).unlink()  # 模拟文件已被其他进程清理时抛错的后端。

        item = await self.results.save(self.leader, "r", "c", "lookup", "active")
        orphan = self.folder / ("res_" + "b" * 32 + ".txt")
        orphan.write_bytes(b"orphan")
        os.utime(orphan, (time() - 7200,) * 2)

        def sweep():
            with closing(SQLiteStorage(self.path, artifact_backend=StrictFiles(self.folder))) as worker:
                return asyncio.run(worker.artifacts.cleanup())

        counts = await asyncio.gather(asyncio.to_thread(sweep), asyncio.to_thread(sweep))
        self.assertEqual(sum(counts), 1)
        self.assertFalse(orphan.exists())
        self.assertEqual(self.results.read(self.leader, item.result_id), "active")

    async def test_invalid_attachment_and_damaged_content_fail_closed(self):
        item = await self.results.save(self.leader, "reply", "call", "lookup", "data")
        for ids in (["../secret"], [item.result_id] * 2, ["res_" + f"{n:032x}" for n in range(MAX_ATTACHMENTS + 1)]):
            with self.assertRaises(ArtifactError):
                self.store.send_mail(self.leader, member_key("room", "B"), "Leader", "data", "op", attachments=ids)
        self.assertFalse(self.store.pending_jobs())
        path = self.folder / (item.result_id + ".txt")
        path.write_bytes(b"tada")  # 等长损坏也要检测。
        with self.assertRaises(ArtifactError):
            self.results.read(self.leader, item.result_id)
        with self.assertRaises(ArtifactError):
            await self.results.save(self.leader, "reply", "call", "lookup", "data")
        path.unlink()
        with self.assertRaises(ArtifactError):
            await self.results.aread(self.leader, item.result_id)
        with self.assertRaises(ArtifactError):
            LocalArtifactBackend(self.folder).read("../team.sqlite3", 10)

    async def test_cleanup_preserves_open_roots_and_reclaims_stale_orphans(self):
        item = await self.results.save(self.leader, "r", "c", "tool", "data")
        self.store.finish_job(self.leader, "succeeded")
        active = self.start("room")
        expired = item.expires_at + 1
        self.assertEqual(await self.results.cleanup(now=expired), 0)
        with patch("core.adapters.sqlite.artifacts.time", return_value=expired):
            self.assertEqual(self.results.get(active, item.result_id), item)
        self.store.finish_job(active, "succeeded")
        with (patch("core.adapters.sqlite.artifacts.time", return_value=expired),
              patch("core.adapters.sqlite.history.time", return_value=expired)):
            later = self.start("room")
            with self.assertRaises(ArtifactError):
                self.results.read(later, item.result_id)
        orphan = self.folder / ("res_" + "a" * 32 + ".txt")
        orphan.write_bytes(b"orphan")
        os.utime(orphan, (time() - 7200,) * 2)
        unrelated = self.folder / "private.txt"
        unrelated.write_bytes(b"unrelated")
        self.assertEqual(await self.results.cleanup(now=expired), 2)
        self.assertEqual(list(self.folder.iterdir()), [unrelated])

    async def test_limit_is_shared_across_workers_and_resets_on_new_request(self):
        self.results.charge(self.leader, 10)
        self.store.send_mail(self.leader, member_key("room", "Editor"), "Leader", "inspect", "a")
        with closing(SQLiteStorage(self.path, artifact_read_limit=2)) as worker:
            member = worker.claim_job(worker.pending_jobs()[0].job_id)
            worker.artifacts.charge(member, 2)
            with self.assertRaises(ArtifactError):
                self.results.charge(self.leader, 10)
            worker.finish_job(member, "succeeded")
        self.store.finish_job(self.leader, "succeeded")
        self.results.charge(self.start("room"), 2)

    async def test_cancellation_while_saving_does_not_publish_a_stale_result(self):
        started, resume = Event(), Event()

        class SlowFiles(LocalArtifactBackend):
            def write(self, result_id, data):
                started.set()
                resume.wait(5)
                super().write(result_id, data)

        backend = SlowFiles(self.folder)
        with closing(SQLiteStorage(self.path, artifact_backend=backend, artifact_max_bytes=8)) as worker:
            root = worker.enqueue_message("test", "query", None)
            job = worker.claim_job(root.job_id)
            with self.assertRaises(ArtifactError):
                await worker.artifacts.save(job, "r", "c", "lookup", "中文超限")
            saving = asyncio.create_task(worker.artifacts.save(job, "r", "c", "lookup", "ok"))
            self.assertTrue(await asyncio.to_thread(started.wait, 3))
            try:
                self.store.cancel_job(root)
            finally:
                resume.set()
            with self.assertRaises(JobStopped):
                await saving
            self.assertFalse(worker.artifacts.visible(job))
            self.assertEqual(list(self.folder.iterdir()), [])
