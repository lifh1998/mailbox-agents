"""工作空间权限、旧库兼容与真实 SQLite 并发容量回归。"""

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from agentscope.state import AgentState

from core.adapters.artifacts import LocalArtifactBackend
from core.adapters.sqlite import SQLiteStorage
from core.domain.artifacts import (
    ArtifactError,
    ArtifactKind,
    ArtifactQuota,
    ArtifactQuotaExceeded,
    ArtifactScope,
    validate_name,
)
from core.domain.identity import conversation_key, member_key


class WorkspaceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "space.db"
        self.quota = ArtifactQuota(max_bytes=100)
        self.store = SQLiteStorage(self.path, artifact_quota=self.quota)
        self.addCleanup(self.store.close)
        self.artifacts = self.store.artifacts
        self.folder = self.path.with_name(self.path.name + ".artifacts")

    def start(self, user="alice", room="room", store=None):
        db = store or self.store
        request = db.enqueue_message(conversation_key(user, room), "review", None)
        return db.claim_job(request.job_id)

    async def save(self, job, key, size=10, **kwargs):
        return await self.artifacts.save(job, "reply", key, "work", "a" * size, name=key + ".txt", **kwargs)

    def test_names_and_watermarks_are_checked(self):
        for name in ("", ".", "..", "a/b.txt", r"a\b", "C:out", "foo.", "con.txt", "a|b", "LPT1", "x" * 129):
            with self.subTest(name=name), self.assertRaises(ArtifactError):
                validate_name(name)
        self.assertEqual(validate_name(" 测算.json "), "测算.json")
        for opts in ({"max_bytes": 0}, {"low_watermark": .91}, {"high_watermark": 1.2}):
            with self.assertRaises(ValueError):
                ArtifactQuota(**opts)

    async def test_task_agent_session_and_user_visibility(self):
        owner = self.start()
        other = self.start(room="other")
        foreign = self.start(user="bob")
        actor = member_key(owner.conversation_id, "Editor")
        files = {s: await self.save(owner, s.value, scope=s) for s in ArtifactScope}
        task = files[ArtifactScope.TASK].result_id
        for op in (lambda: self.artifacts.pin(owner, task),
                   lambda: self.artifacts.share(owner, task, ArtifactScope.USER)):
            with self.assertRaises(ArtifactError):
                op()
        self.store.send_mail(owner, actor, "Leader", "Review", "assign", attachments=[task])
        self.store.finish_job(owner, "succeeded")
        editor = self.store.claim_job(self.store.pending_jobs()[0].job_id)
        self.assertEqual({f.scope for f in self.artifacts.visible(editor)}, {ArtifactScope.SESSION, ArtifactScope.USER})
        mail = self.store.unread_mail(editor)
        self.store.bind_input(editor, AgentState(session_id=actor), [seq for seq, _ in mail])
        self.assertEqual(len(self.artifacts.visible(editor)), 3)
        self.assertEqual(self.artifacts.read(editor, task), "a" * 10)
        self.assertEqual(self.artifacts.visible(other), [files[ArtifactScope.USER]])
        self.assertEqual(self.artifacts.visible(foreign), [])
        for item in files.values():
            with self.assertRaises(ArtifactError):
                self.artifacts.get(foreign, item.result_id)
        with self.assertRaises(ArtifactError):
            await self.save(editor, "copy", sources=(task,))
        derived = await self.save(editor, "temp", sources=(task,), scope=ArtifactScope.TASK)
        self.assertEqual(derived.sources, (task,))
        self.store.finish_job(editor, "succeeded")
        next_job = self.start()
        self.assertEqual(len(self.artifacts.visible(next_job)), 3)
        with self.assertRaises(ArtifactError):
            self.artifacts.get(editor, task)
        self.assertEqual(await self.artifacts.cleanup(), 2)

    async def test_only_the_owner_can_change_visibility_and_retention(self):
        owner = self.start()
        peer = self.start(room="peer")
        item = await self.save(owner, "report", kind=ArtifactKind.INTERMEDIATE)
        self.assertEqual(self.artifacts.visible(peer), [])
        rid = item.result_id
        shared = self.artifacts.share(owner, rid, ArtifactScope.USER, deliverable=True)
        self.assertEqual(shared.kind, ArtifactKind.DELIVERABLE)
        self.assertEqual(self.artifacts.get(peer, rid), shared)
        reader = self.artifacts.for_session(peer.conversation_id)
        self.assertEqual(reader.visible(), [shared])
        self.assertEqual(await reader.aread(rid), "a" * 10)
        self.assertEqual(reader.usage(), self.artifacts.usage(peer))
        self.assertEqual(self.artifacts.share(owner, rid, ArtifactScope.USER, deliverable=True), shared)
        with self.assertRaises(ArtifactError):
            self.artifacts.share(owner, rid, ArtifactScope.SESSION)
        with self.assertRaises(ArtifactError):
            self.artifacts.pin(peer, rid)
        with self.assertRaises(ArtifactError):
            self.artifacts.share(peer, rid, ArtifactScope.USER)
        pinned = self.artifacts.pin(owner, rid)
        self.assertTrue(pinned.pinned)
        self.assertEqual(await self.save(owner, "report", kind=ArtifactKind.INTERMEDIATE), pinned)
        with self.assertRaises(ArtifactError):
            await self.save(owner, "report", kind=ArtifactKind.INTERMEDIATE, scope=ArtifactScope.USER)
        self.assertFalse(self.artifacts.pin(owner, rid, False).pinned)

    async def test_ttl_and_pressure_do_not_delete_evidence_favorites_uploads_or_deliveries(self):
        owner = self.start()
        audit = await self.save(owner, "audit", kind=ArtifactKind.EVIDENCE, size=20)
        for kind in (ArtifactKind.UPLOAD, ArtifactKind.DELIVERABLE):
            await self.save(owner, kind.value, kind=kind, size=20)
        keep = await self.save(owner, "pinned", size=20)
        self.artifacts.pin(owner, keep.result_id)
        with self.assertRaises(ArtifactError):
            self.artifacts.get(owner, audit.result_id)
        with self.assertRaises(ArtifactError):
            await self.artifacts.evidence(owner, audit.result_id, "reply", "wrong", "work")
        self.assertEqual(await self.artifacts.evidence(owner, audit.result_id, "reply", "audit", "work"), "a" * 20)
        self.store.finish_job(owner, "succeeded")
        self.assertEqual(await self.artifacts.cleanup(now=keep.expires_at + 1), 0)
        current = self.start()
        old = await self.save(current, "old")
        self.store.finish_job(current, "succeeded")
        current = self.start()
        before = set(self.folder.iterdir())
        with self.assertRaises(ArtifactQuotaExceeded):
            await self.save(current, "new", size=41)
        self.assertEqual(self.artifacts.get(current, old.result_id), old)
        self.assertEqual(set(self.folder.iterdir()), before)
        self.assertEqual(self.artifacts.usage(current).protected_bytes, 60)
        self.assertEqual(self.artifacts.retention.evidence_bytes("alice"), 20)
        self.assertEqual(self.artifacts.usage(self.start(user="bob")).used_bytes, 0)

    async def test_private_receipts_never_evict_workspace_files_but_keep_the_single_file_limit(self):
        owner = self.start()
        ordinary = await self.save(owner, "ordinary", size=89)
        self.store.finish_job(owner, "succeeded")
        job = self.start()
        receipt = await self.save(job, "receipt", kind=ArtifactKind.EVIDENCE, size=120)
        self.assertEqual(self.artifacts.visible(job), [ordinary])
        self.assertEqual(self.artifacts.usage(job).used_bytes, 89)
        self.assertEqual(await self.artifacts.cleanup(), 0)
        self.assertEqual(self.artifacts.retention.evidence_bytes("bob"), 0)
        with closing(SQLiteStorage(self.path, artifact_max_bytes=120, artifact_quota=self.quota)) as db:
            other = self.start(room="second", store=db)
            with self.assertRaisesRegex(ArtifactError, "单份"):
                await db.artifacts.save(other, "r", "big", "work", "b" * 121, kind=ArtifactKind.EVIDENCE)
            self.assertEqual(db.artifacts.retention.evidence_bytes("alice"), 120)
            with self.assertRaises(ArtifactError):
                await db.artifacts.evidence(other, receipt.result_id, "reply", "receipt", "work")
        self.assertEqual(await self.artifacts.aread(job, ordinary.result_id), "a" * 89)

    async def test_eviction_order_and_low_watermark(self):
        creator = self.start()
        for index in range(4):
            await self.save(creator, f"read{index}")
        await self.save(creator, "mid", kind=ArtifactKind.INTERMEDIATE, size=20)
        await self.save(creator, "scratch", scope=ArtifactScope.TASK)
        await self.save(creator, "mid2", kind=ArtifactKind.INTERMEDIATE, size=10)
        self.store.finish_job(creator, "succeeded")
        current = self.start()
        # 新文件使使用量达到 90，目标为 75，先释放 10 字节临时件和较早的 20 字节中间件。
        await self.save(current, "latest")
        self.assertEqual(self.artifacts.usage(current).used_bytes, 60)
        self.assertEqual({f.name for f in self.artifacts.visible(current)},
                         {"latest.txt", "mid2.txt", "read0.txt", "read1.txt", "read2.txt", "read3.txt"})
        reader = self.artifacts.for_session(current.conversation_id)
        refreshed = next(a for a in reader.visible() if a.name == "read0.txt")
        await reader.aread(refreshed.result_id)
        await self.save(current, "more", size=30)
        self.assertEqual(self.artifacts.usage(current).used_bytes, 70)
        self.assertEqual({f.name for f in reader.visible()},
                         {"latest.txt", "more.txt", "read0.txt", "read2.txt", "read3.txt"})
        self.assertEqual(reader.visible(limit=2, offset=2), reader.visible()[2:4])

    async def test_cross_session_inputs_hold_only_their_real_sources(self):
        creator = self.start()
        protected = await self.save(creator, "active", size=35, scope=ArtifactScope.USER)
        old = await self.save(creator, "unused", size=35, scope=ArtifactScope.USER)
        self.store.finish_job(creator, "succeeded")
        worker = self.start(room="other")
        await self.artifacts.aread(worker, protected.result_id)
        writer = self.start(room="writer")
        await self.save(writer, "new", size=30)
        with self.assertRaises(ArtifactError):
            self.artifacts.get(worker, old.result_id)
        self.assertEqual(self.artifacts.get(worker, protected.result_id), protected)
        expired = protected.expires_at + 1
        with patch("core.adapters.sqlite.artifacts.time", return_value=expired):
            self.assertEqual(self.artifacts.get(worker, protected.result_id), protected)
            with self.assertRaises(ArtifactError):
                self.artifacts.get(writer, protected.result_id)
        self.store.finish_job(worker, "succeeded")
        self.assertEqual(await self.artifacts.cleanup(now=expired), 1)

    async def test_concurrent_workers_cannot_both_spend_the_last_bytes(self):
        writing = Barrier(2, timeout=5)

        class SimultaneousFiles(LocalArtifactBackend):
            def write(self, result_id, data):
                writing.wait()
                super().write(result_id, data)

        def produce(room):
            with closing(SQLiteStorage(self.path, artifact_backend=SimultaneousFiles(self.folder),
                                       artifact_quota=self.quota)) as db:
                job = self.start(room=room, store=db)
                try:
                    return asyncio.run(db.artifacts.save(job, "r", "c", "tool", "x" * 60))
                except ArtifactQuotaExceeded:
                    return None

        outcomes = await asyncio.gather(*(asyncio.to_thread(produce, room) for room in ("first", "second")))
        self.assertEqual(sum(item is not None for item in outcomes), 1)
        self.assertEqual(len(list(self.folder.iterdir())), 1)
        self.assertEqual(self.artifacts.for_session(conversation_key("alice", "first")).usage().used_bytes, 60)

    async def test_registration_rollback_keeps_all_quota_victims(self):
        old = self.start()
        item = await self.save(old, "large", size=78)
        self.store.finish_job(old, "succeeded")
        current = self.start()
        files = set(self.folder.iterdir())
        with patch.object(self.artifacts.catalog, "register", side_effect=sqlite3.OperationalError("test")):
            with self.assertRaises(sqlite3.OperationalError):
                await self.save(current, "report", size=40)
        self.assertEqual(set(self.folder.iterdir()), files)
        self.assertEqual(self.artifacts.usage(current).used_bytes, 78)
        self.assertEqual(await self.artifacts.aread(current, item.result_id), "a" * 78)

    async def test_approval_reference_protects_an_existing_file_without_changing_its_scope(self):
        old = self.start()
        item = await self.save(old, "report", size=70)
        self.store.finish_job(old, "succeeded")
        applicant = self.start()
        other = self.start(room="elsewhere")
        with self.assertRaises(ArtifactError):
            self.artifacts.retain_owned(other, item.result_id)
        self.assertEqual(self.artifacts.retain_owned(applicant, item.result_id), item)
        with self.assertRaises(ArtifactQuotaExceeded):
            await self.save(other, "larger", size=40)
        self.assertEqual(self.artifacts.visible(other), [])
        self.assertFalse(self.artifacts.get(applicant, item.result_id).pinned)
        self.store.finish_job(applicant, "succeeded")
        await self.save(other, "larger", size=40)
        self.assertEqual(self.artifacts.usage(other).used_bytes, 40)

    async def test_legacy_store_is_migrated_to_the_local_user(self):
        legacy = Path(self.path.parent) / "legacy.db"
        with closing(sqlite3.connect(legacy)) as connection:
            connection.executescript("""
                CREATE TABLE artifacts(result_id TEXT PRIMARY KEY, conversation_id TEXT, actor_session_key TEXT,
                    root_job_id TEXT, job_id TEXT, reply_id TEXT, call_id TEXT, tool_name TEXT, size_bytes INTEGER,
                    digest TEXT, created_at REAL, expires_at REAL, UNIQUE(job_id,reply_id,call_id));
                INSERT INTO artifacts VALUES('res_1234567890abcdef1234567890abcdef', 'docs', 'docs', 'r',
                    'j', 'rep', 'call', 'tool', 10, '', 1, 9999999999);
            """)
        with closing(SQLiteStorage(legacy)) as upgraded:
            self.assertEqual(upgraded.artifacts.for_session("docs").visible()[0].scope, ArtifactScope.AGENT)
            self.assertFalse(upgraded.artifacts.for_session(conversation_key("alice", "docs")).visible())
