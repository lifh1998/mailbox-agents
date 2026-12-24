"""会话分页、增量事件与旧状态兼容。只使用临时 PostgreSQL 和本地总线。"""

from contextlib import aclosing, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import get_ident
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from agentscope.message import AssistantMsg, UserMsg
from agentscope.state import AgentState
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.auth import register_identity
from app.api.routes import register_routes
from app.service.chat_service import ChatService
from app.service.subscription_service import SubscriptionService
from core import AgentScopeSessionManager
from core.adapters.bus.memory import InMemoryConversationBus
from core.contracts.identity import conversation_key
from core.features.session.queries import SessionQueries
from core.runtime.snapshots import AgentSnapshot
from tests.support.postgres import TestStorage, connect


class SessionPagesTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "chat"
        self.store = TestStorage(self.path)
        self.addCleanup(self.store.close)
        self.room = conversation_key("alice", "room")
        self.queries = SessionQueries(self.store, AgentSnapshot.reader(self.store),
                                      read_pending=AgentSnapshot.reader(self.store, pending_only=True))

    def test_http_window_and_backwards_cursor_do_not_load_full_sdk_state(self):
        state = AgentState(session_id=self.room)
        for i in range(100):
            state.context.extend([UserMsg("u", f"question {i}"), AssistantMsg("Leader", f"answer {i}")])
        self.store.save(state)
        self.assertEqual(len(self.queries.get_session(self.room).messages), 200)
        app = FastAPI()
        register_identity(app, None)
        register_routes(app)
        app.state.services = SimpleNamespace(chat=ChatService(SimpleNamespace(queries=self.queries), "Leader"))
        url = "/api/sessions/room"
        with (
            TestClient(app) as client,
            patch.object(self.store._states, "load", side_effect=AssertionError("unexpected state load")),
            patch.object(self.store.history, "report_ids", side_effect=AssertionError("unexpected report scan")),
        ):
            head = client.get(url, params={"user_id": "alice"}).json()
            self.assertEqual(len(head["messages"]), 40)
            self.assertEqual(head["next_before"], 161)
            self.assertEqual(self.queries.snapshot(self.room), head)
            self.assertNotIn("messages", self.queries.progress(self.room))
            state.context.append(UserMsg("u", "late"))
            self.store.save(state)
            items, cursor = head["messages"], head["next_before"]
            while cursor is not None:
                page = client.get(url + "/messages", params={"user_id": "alice", "before": cursor, "limit": 37})
                self.assertEqual(page.status_code, 200)
                page = page.json()
                items = page["messages"] + items
                cursor = page["next_before"]
            self.assertEqual([item["seq"] for item in items], list(range(1, 201)))
            self.assertEqual([item["text"] for item in items], [m.get_text_content() for m in state.context[:-1]])
            self.assertEqual(client.get(url + "/messages?user_id=bob").json()["messages"], [])
            for query in ["before=0", "before=-1", "before=bad", "before=9223372036854775808", "limit=101"]:
                self.assertEqual(client.get(url + "/messages?" + query).status_code, 422)

    def test_legacy_snapshot_and_changed_tail_use_same_projection_in_one_transaction(self):
        state = AgentState(session_id=self.room, context=[UserMsg("u", "a"), AssistantMsg("Leader", "b")])
        with connect(self.path) as db:
            db.execute("INSERT INTO sessions(session_id,state_json) VALUES (%s,%s)",
                       (self.room, state.model_dump_json()))
        with self.store.read_snapshot():
            self.assertEqual([m["text"] for m in self.queries.snapshot(self.room)["messages"]], ["a", "b"])
            self.assertTrue(self.store._states.needs_projection(self.room))
        with patch.object(self.store._states, "project_legacy", wraps=self.store._states.project_legacy) as populate:
            for _ in range(2):
                self.assertEqual([m["text"] for m in self.queries.snapshot(self.room)["messages"]], ["a", "b"])
            populate.assert_called_once_with(self.room)
        with connect(self.path) as db:
            row = db.execute("SELECT state_json FROM sessions WHERE session_id = %s", (self.room,)).fetchone()
            self.assertEqual(row["state_json"], state.model_dump_json())
        self.store.save(state)
        state.context[-1].content[0].text = "edited"
        self.store.save(state)
        with self.assertRaisesRegex(RuntimeError, "rollback"), self.store.transaction():
            state.context.append(UserMsg("u", "rollback"))
            self.store.save(state)
            raise RuntimeError("rollback")
        self.assertEqual([m["text"] for m in self.queries.snapshot(self.room)["messages"]], ["a", "edited"])
        self.assertEqual(len(self.store.load(self.room).context), 2)


class ReplayTests(IsolatedAsyncioTestCase):
    async def test_subscription_uses_worker_and_restarts_from_the_bounded_window(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "sub"
        room = "restart"
        state = AgentState(session_id=room, context=[UserMsg("u", f"older-{i}") for i in range(80)])

        def sessions(store):
            return AgentScopeSessionManager(
                store, lambda *_: self.fail("不应调用模型"), entry_name="Leader", retryable=lambda _: True,
            )

        loop_thread = get_ident()
        with closing(TestStorage(path)) as db:
            db.save(state)
            manager = sessions(db)
            pending = db.load_pending

            def check_thread(key):
                self.assertNotEqual(loop_thread, get_ident())
                return pending(key)

            subscription = SubscriptionService(manager.subscriptions)
            with patch.object(db, "load_pending", check_thread):
                async with aclosing(subscription.stream(room, "", lambda event: event)) as stream:
                    initial = await anext(stream)
                    self.assertEqual(len(initial["data"]["messages"]), 40)
                    accepted = await manager.submit(room, "latest")
                    update = await anext(stream)
                    self.assertEqual(update["type"], "jobs_changed")
                    self.assertNotIn("messages", update["data"])
                    job = db.claim_job(accepted.job_id)
                    state.context.extend([
                        UserMsg("u", "latest", metadata={"root_job_id": job.root_job_id}),
                        AssistantMsg("Leader", "answer", metadata={"root_job_id": job.root_job_id}),
                    ])
                    db.finish_job(job, "succeeded", state)
                    bus = manager.get_bus(room)
                    await bus.emit("done", await db.run_sync(lambda: manager.queries.progress(room)),
                                   root_job_id=job.root_job_id, job_id=job.job_id)
                    final = await anext(stream)
                    self.assertEqual(final["data"]["messages"][-1]["answer_text"], "answer")
                    self.assertEqual(len(final["data"]["messages"]), 40)
                    self.assertFalse(any("messages" in e["data"] for e in bus._events))
            self.assertFalse(bus._subscribers)
            await manager.shutdown()
        with closing(TestStorage(path)) as reopened:
            restarted = sessions(reopened)
            async with aclosing(restarted.events(room, final["id"])) as stream:
                restored = await anext(stream)
                self.assertEqual(restored["type"], "snapshot")
                self.assertEqual(restored["data"]["messages"], final["data"]["messages"])
                self.assertEqual(restored["data"]["message_jobs"][0]["job_id"], job.root_job_id)
            await restarted.shutdown()

    async def test_interrupted_deltas_cannot_span_a_tool_call(self):
        bus = InMemoryConversationBus("demo", generation="demo")
        stamp = dict(turn_id="t", agent="Leader", job_id="j", root_job_id="root")
        await bus.answer_delta("A", **stamp)
        await bus.answer_delta("B", **stamp)
        await bus.emit("activity", {"kind": "tool"}, **stamp)
        await bus.answer_delta("C", **stamp)
        await bus.close()
        async with aclosing(bus.listen("demo:1", dict)) as stream:
            frames = [event async for event in stream]
        self.assertEqual([e["type"] for e in frames], ["answer_segment", "activity", "answer_segment"])
        self.assertEqual([e["data"].get("text") for e in frames], ["AB", None, "C"])
