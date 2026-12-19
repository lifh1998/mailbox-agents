"""对账、慢客户端和总线回收，仅模拟 Redis 的网络边界。"""

import asyncio
import gc
import weakref
from contextlib import aclosing
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from redis.exceptions import RedisError

from core.adapters.bus.memory import InMemoryConversationBus
from core.adapters.bus.redis import RedisConversationBus
from core.session.events import SessionEvents


class SubscriptionTests(IsolatedAsyncioTestCase):
    async def test_cache_keeps_publishers_and_subscribers_connected_after_eviction(self):
        sessions = SessionEvents("Leader", lambda _: {}, InMemoryConversationBus, cache_size=2)
        self.addAsyncCleanup(sessions.close)
        publisher = sessions.get_bus("running")
        async with aclosing(sessions.subscribe("watching")) as viewer:
            await anext(viewer)
            idle = weakref.ref(sessions.get_bus("idle"))
            old_cursor = idle().generation + ":0"
            for index in range(20):
                sessions.get_bus(str(index))
            gc.collect()
            self.assertIsNone(idle())
            self.assertIs(sessions.get_bus("running"), publisher)
            await sessions.get_bus("watching").emit("progress", {"step": 1})
            async with asyncio.timeout(2):
                self.assertEqual((await anext(viewer))["data"], {"step": 1})
            async with aclosing(sessions.subscribe("idle", old_cursor)) as resumed:
                self.assertEqual((await anext(resumed))["type"], "snapshot")
        await sessions.close()
        self.assertTrue(publisher.closed)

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
