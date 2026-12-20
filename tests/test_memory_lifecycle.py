"""团队真实启动、跨会话召回与持久化提取任务的生命周期。"""

import asyncio
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from config import RuntimeSettings
from core import Memory, TeamApp
from core.adapters.sqlite import SQLiteStorage
from core.domain.identity import conversation_key
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call


class RecordingModel(ScriptedModel):
    """仅在记忆选择器上延迟返回。前台对话和完整性检查沿用标准夹具。"""

    def __init__(self):
        super().__init__(self.reply)
        self.entered = asyncio.Event()
        self.resume = asyncio.Event()
        self.seen = []

    def reply(self, messages, tools):
        self.seen.append(([m.get_text_content() for m in messages], {t["function"]["name"] for t in tools}))
        return text_response("Done")

    async def __call__(self, messages, *, tools, **kwargs):
        if len(tools) == 1 and tools[0]["function"]["name"] == "GenerateStructuredOutput":
            fields = tools[0]["function"]["parameters"]["properties"]
            if set(fields) == {"items"}:
                self.entered.set()
                await self.resume.wait()
                return call_tools(tool_call("GenerateStructuredOutput", items=[
                    {"source": 0, "key": "format", "category": "preference", "content": "以后请按表格展示"},
                ]))
        return await super().__call__(messages, tools=tools, **kwargs)


class MemoryLifecycleTests(IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "memory.db"
        self.model = RecordingModel()
        self.enterContext(patch("core.runtime.memory_worker.POLL_SECONDS", 0.02))

    async def ask(self, team, name, text, user="alice"):
        room = conversation_key(user, name)
        turn = await team.sessions.submit(room, text)
        async with asyncio.timeout(10):
            while team.sessions.get(room).busy:
                await asyncio.sleep(.01)
        self.assertEqual(team.tasks.get(room, turn.root_job_id).status, "succeeded")
        return self.model.seen[-1]

    def test_explicit_opt_in_and_validation(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(RuntimeSettings.from_env().memory)
        with patch.dict("os.environ", {"TEAM_MEMORY": "on", "TEAM_MEMORY_AUTO_EXTRACT": "off",
                                       "TEAM_MEMORY_TOP_K": "3"}, clear=True):
            self.assertEqual(RuntimeSettings.from_env().memory, Memory(auto_extract=False, top_k=3))
        with patch.dict("os.environ", {"TEAM_MEMORY": "typo"}, clear=True), self.assertRaises(ValueError):
            RuntimeSettings.from_env()
        for params in ({"top_k": True}, {"top_k": 21}, {"temporary_days": -1}, {"token_budget": 0}):
            with self.assertRaises(ValueError):
                Memory(**params)

    async def test_background_does_not_block_new_messages_and_restarts_with_original_work(self):
        app = TeamApp(memory=Memory(enable_tools=False))
        with closing(SQLiteStorage(self.path)) as db:
            async with TeamApp().open(db, self.model) as team:
                _, tools = await self.ask(team, "old", "以前请用英文")
                self.assertNotIn("recall", tools)
                self.assertFalse(self.model.entered.is_set())
            async with app.open(db, self.model) as team:
                self.assertIsNone(db.memories.claim())
                _, tools = await self.ask(team, "one", "以后请按表格展示")
                self.assertNotIn("remember", tools)
                await asyncio.wait_for(self.model.entered.wait(), 5)
                await self.ask(team, "one", "还有一件事")
                self.assertEqual(db.memories.candidates("alice", "leader"), [])
            self.assertIsNone(db.memories.claim())

        self.model.resume.set()
        with closing(SQLiteStorage(self.path)) as db:
            async with app.open(db, self.model) as team, asyncio.timeout(10):
                while not db.memories.candidates("alice", "leader"):
                    await asyncio.sleep(.01)
                messages, _ = await self.ask(team, "two", "查一下近期情况")
                self.assertIn("以后请按表格展示", str(messages))
                self.assertNotIn("长期记忆", db.load(conversation_key("alice", "two")).model_dump_json())
                messages, _ = await self.ask(team, "two", "查一下近期情况", user="bob")
                self.assertNotIn("以后请按表格展示", str(messages))
            async with TeamApp().open(db, self.model) as team:
                messages, _ = await self.ask(team, "off", "查一下近期情况")
                self.assertNotIn("以后请按表格展示", str(messages))
                self.assertEqual(len(db.memories.candidates("alice", "leader")), 1)
