"""同一接口在不同总线与存储实现下的行为。"""

from contextlib import aclosing, nullcontext
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock

from agentscope.state import AgentState

from core.adapters.base import BaseJobStorage
from core.adapters.bus.memory import InMemoryConversationBus
from core.adapters.bus.redis import RedisConversationBus
from core.adapters.history import ExecutionHistory
from core.domain.jobs import Job, JobStopped
from core.ports.bus import ConversationBus


class ProbeBus(ConversationBus):
    def __init__(self):
        self.closed_stream = False

    async def _publish(self, event):
        self.event = event

    async def _read(self, cursor):
        try:
            yield {"type": "snapshot", "id": "generation:0"}
            yield None
            yield {"id": "generation:1", **self.event}
        finally:
            self.closed_stream = True


class BusContracts(IsolatedAsyncioTestCase):
    async def test_template_owns_metadata_snapshot_ping_and_unsubscribe(self):
        bus = ProbeBus()
        original = {"turn_id": "view"}
        await bus.emit("done", original, turn_id="turn", job_id="job", root_job_id="root", agent="entry")
        self.assertEqual(original, {"turn_id": "view"})
        async with aclosing(bus.listen("", lambda: {"fresh": True})) as stream:
            self.assertEqual(await anext(stream), {"type": "snapshot", "id": "generation:0", "data": {"fresh": True}})
            self.assertEqual(await anext(stream), {"type": "ping"})
            self.assertEqual((await anext(stream))["data"], {
                "turn_id": "view", "event_turn_id": "turn", "job_id": "job", "root_job_id": "root", "agent": "entry",
            })
        self.assertTrue(bus.closed_stream)

    async def test_both_adapters_publish_the_same_event_payload(self):
        # 数据库客户端只模拟网络边界，执行真实的 Redis 编解码和订阅实现。
        client = Mock()
        pipe = Mock(execute=AsyncMock())
        client.pipeline.return_value.__aenter__ = AsyncMock(return_value=pipe)
        client.pipeline.return_value.__aexit__ = AsyncMock(return_value=False)
        client.xrevrange = AsyncMock(return_value=[])
        client.xread = AsyncMock(side_effect=lambda *a, **k: [
            ("stream", [("1-0", pipe.xadd.call_args.args[1])]),
        ])
        received = []
        for bus in (InMemoryConversationBus("room"), RedisConversationBus(client, "ns", "room")):
            async with aclosing(bus.listen("expired", lambda: {"count": 0})) as stream:
                self.assertEqual((await anext(stream))["data"], {"count": 0})
                await bus.emit("activity", {"n": 1}, agent="member", job_id="j", root_job_id="r")
                item = await anext(stream)
                received.append((item["type"], item["data"]))
            await bus.close()
        self.assertEqual(received[0], received[1])
        pipe.execute.assert_awaited_once()


class ProbeStorage(BaseJobStorage):
    def __init__(self):
        super().__init__()
        self.writes = []
        self.current = Job(
            job_id="j", root_job_id="j", conversation_id="room", actor_session_key="room",
            kind="message", status="running", turn_id="t", input_json="{}", inbox_seq=None,
            reply_id=None, attempts=1, input_bound=False, last_error=None, cancel_requested=False,
            effect_committed=False, owner_id=self._owner, lease_until=float("inf"),
        )

    def transaction(self):
        return nullcontext()

    def get_job(self, job_id):
        return self.current

    def _save_checkpoint(self, job, state):
        self.writes.append("checkpoint")

    def _finish(self, job, status, state=None, detail=None):
        self.writes.append((status, state))


class StorageContracts(TestCase):
    def test_new_history_driver_receives_only_public_content_and_a_stable_key(self):
        class TestHistory(ExecutionHistory):
            def _append(self, job, kind, content, **stamp):
                self.captured = content, stamp

        history = TestHistory()
        job = replace(ProbeStorage().current, actor_session_key="room::Editor", input_json='{"step_id":"s1"}')
        history.record(job, "tool_call", 'token="private"', name="review")
        content, stamp = history.captured
        self.assertNotIn("private", content)
        self.assertEqual(stamp, {"name": "review", "actor": "Editor", "step_id": "s1", "key": "j:1:tool_call"})

    def test_all_drivers_reject_expired_replaced_and_foreign_claims(self):
        store = ProbeStorage()
        first = store.current
        for changed in ({"lease_until": 0}, {"turn_id": "new"}, {"attempts": 2}, {"owner_id": "other"}, {"status": "queued"}):
            store.current = replace(first, **changed)
            with self.assertRaises(JobStopped):
                store.checkpoint_job(first, AgentState())
            self.assertFalse(store.finish_job(first, "succeeded"))
        self.assertEqual(store.writes, [])

    def test_cancelled_request_cannot_commit_an_agent_snapshot(self):
        store = ProbeStorage()
        job = store.current
        store.checkpoint_job(job, AgentState())
        store.current = replace(job, cancel_requested=True)
        with self.assertRaises(JobStopped):
            store.checkpoint_job(job, AgentState())
        self.assertTrue(store.finish_job(job, "succeeded", AgentState()))
        self.assertEqual(store.writes, ["checkpoint", ("cancelled", None)])
