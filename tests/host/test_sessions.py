"""会话隔离、HTTP 幂等、慢订阅者以及 Redis 回放与唤醒。"""

import asyncio
import os
from contextlib import aclosing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app import create_app
from app.settings import RuntimeSettings
from core.adapters.bus.memory import InMemoryConversationBus
from core.adapters.bus.redis import RedisConversationBus, RedisWakeSignal
from core.features.session.subscriptions import SessionEvents
from tests.support.model import ScriptedModel, call_tools, text_response, tool_call
from tests.support.postgres import test_factory as storage_for

BASE = "/api/sessions/demo"


class UserScopeHttpTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "workspace.db"

    @contextmanager
    def client(self, respond, members=()):
        model = ScriptedModel(respond)
        model.client = SimpleNamespace(close=AsyncMock())
        with patch("app.bootstrap.resources.build_model", return_value=model):
            app = create_app(storage_factory=storage_for(self.db), settings=RuntimeSettings(), members=members)
            with TestClient(app) as client:
                yield client

    def wait_for(self, client, user, condition):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            view = client.get(BASE, params={"user_id": user}).json()
            if condition(view):
                return view
            sleep(0.02)
        self.fail("等待状态超时")

    def test_same_session_and_request_id_have_independent_jobs_and_history(self):
        def respond(messages, tools):
            if any(b.name == "ask_user" for m in messages for b in m.get_content_blocks("tool_result")):
                return text_response("Confirmed")
            return call_tools(tool_call("ask_user", question="Which version?"))

        with self.client(respond) as client:
            sent = {"request_id": "shared", "text": "Alice private draft"}
            accepted = client.post(BASE + "/messages", json={**sent, "user_id": "alice"})
            self.assertEqual(accepted.status_code, 202, accepted.text)
            info = accepted.json()
            self.assertEqual((info["user_id"], info["session_id"]), ("alice", "demo"))
            again = client.post(BASE + "/messages?user_id=alice", json=sent)
            self.assertEqual(again.json(), info)
            first = self.wait_for(client, "alice", lambda v: v["clarification"])
            self.assertFalse(client.get(BASE).json()["busy"])
            entry = client.get(BASE + "/jobs/" + info["job_id"] + "?user_id=alice").json()
            self.assertEqual(entry["actor_session_key"], "demo")
            second = client.post(BASE + "/messages?user_id=bob", json={**sent, "text": "Bob draft"})
            self.assertEqual(second.status_code, 202)
            self.assertNotEqual(second.json()["root_job_id"], info["root_job_id"])
            view = self.wait_for(client, "bob", lambda v: v["clarification"])
            self.assertNotIn("Alice", str(view))
            root = BASE + "/jobs/" + info["root_job_id"]
            self.assertTrue(client.get(root + "/events?user_id=alice").json())
            self.assertEqual(client.get(root + "?user_id=bob").status_code, 404)
            self.assertEqual(client.get(root + "/events?user_id=bob").status_code, 404)
            self.assertEqual(client.post(root + "/cancel?user_id=bob").status_code, 404)
            self.assertEqual(client.get(BASE + "/jobs").json(), [])
            question = first["clarification"]
            answer = {"reply_id": question["reply_id"], "tool_call_id": question["tool_call_id"],
                      "kind": "text", "value": "two"}
            self.assertEqual(client.post(BASE + "/answer?user_id=bob", json=answer).status_code, 409)
            self.assertEqual(client.post(BASE + "/answer?user_id=alice", json=answer).status_code, 202)
            self.wait_for(client, "alice", lambda v: not v["busy"])
        with self.client(respond) as restarted:
            self.assertIn("Confirmed", restarted.get(BASE + "?user_id=alice").text)
            self.assertNotIn("Alice", restarted.get(BASE + "?user_id=bob").text)
            self.assertIsNotNone(restarted.get(BASE + "?user_id=bob").json()["clarification"])


class SubscriptionTests(IsolatedAsyncioTestCase):
    async def test_lagging_subscriber_resets_without_blocking_its_peer(self):
        bus = InMemoryConversationBus("slow", queue_size=2)
        self.addAsyncCleanup(bus.close)
        view = {"busy": True}
        async with aclosing(bus.listen("", view.copy)) as slow, aclosing(bus.listen("", view.copy)) as fast:
            await anext(slow)
            await anext(fast)
            for i in range(7):
                await bus.answer_delta(str(i))
                self.assertEqual((await anext(fast))["data"]["delta"], str(i))
            await bus.flush_segment()
            self.assertEqual((await anext(fast))["type"], "answer_segment")
            view.update(busy=False, messages=["0123456"])
            await bus.emit("done", view)
            final = await anext(fast)
            self.assertTrue(all(q.qsize() <= 2 for q in bus._subscribers))
            self.assertEqual(await anext(slow), {"type": "snapshot", "id": final["id"], "data": view})
            await bus.emit("activity", {"step": "next"})
            self.assertEqual((await anext(slow))["data"], {"step": "next"})
            await bus.emit("activity", {})
            await bus.close()  # fast 的队列已满，关闭也不能阻塞。
        self.assertFalse(bus._subscribers)

    async def test_redis_recovers_missing_done_when_live_or_resuming_a_valid_cursor(self):
        client = Mock()
        client.xrevrange = AsyncMock(return_value=[("1-0", {})])
        client.xrange = AsyncMock(return_value=[("1-0", {})])
        client.xread = AsyncMock(return_value=[])
        client.pipeline.side_effect = RedisError("transient")
        bus = RedisConversationBus(client, "ns", "room")
        view = {"busy": True, "active": True}
        sessions = SessionEvents("Leader", lambda _: view.copy(), lambda _: bus)
        self.addAsyncCleanup(sessions.close)
        async with aclosing(sessions.subscribe("room")) as live:
            cursor = (await anext(live))["id"]
            self.assertEqual((await anext(live))["type"], "ping")
            view.update(busy=False, active=False, messages=["finished"])
            with self.assertLogs("core.adapters.bus.redis", level="WARNING"):
                await bus.emit("done", view)
            expected = {"type": "snapshot", "id": cursor, "data": view}
            self.assertEqual(await anext(live), expected)
            self.assertEqual((await anext(live))["type"], "ping")
            async with aclosing(sessions.subscribe("room", cursor)) as resumed:
                self.assertEqual(await anext(resumed), expected)
                self.assertIsNone(client.xread.call_args.kwargs.get("block"))
                # 追平后恢复阻塞读，不因重复对账空转或刷新相同页面。
                self.assertEqual(await anext(resumed), {"type": "ping"})
                self.assertGreater(client.xread.call_args.kwargs["block"], 0)

    async def test_redis_replays_before_reconciling_without_erasing_streamed_text(self):
        client = Mock()
        client.xrange = AsyncMock(return_value=[("1-0", {})])
        body = '{"type":"answer_delta","data":{"delta":"A"}}'
        client.xread = AsyncMock(side_effect=[[("room", [("2-0", {"event": body})])], [], []])
        bus = RedisConversationBus(client, "ns", "room")
        view = {"busy": True, "active": True}
        sessions = SessionEvents("Leader", lambda _: view.copy(), lambda _: bus)
        self.addAsyncCleanup(sessions.close)
        async with aclosing(sessions.subscribe("room", "redis:1-0")) as stream:
            self.assertEqual((await anext(stream))["type"], "answer_delta")
            self.assertEqual((await anext(stream))["type"], "ping")
            view.update(busy=True, active=False, pending={"tool_call_id": "call"})
            event = await anext(stream)
            self.assertEqual(event, {"type": "snapshot", "id": "redis:2-0", "data": view})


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
