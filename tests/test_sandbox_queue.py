"""沙箱准入覆盖准备输入和执行，排队时不触碰文件与读取额度。"""

import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from bootstrap.resources import _workspace
from config import SandboxSettings
from core.adapters.sandbox import WasiSandbox
from core.agents.workspace import Invocation, Workspace, WorkspaceSession
from core.domain.artifacts import ArtifactError, ArtifactScope
from core.ports.sandbox import SandboxError, SandboxResult


class SandboxQueueTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(WasiSandbox, "available", return_value=True))
        self.guest = self.enterContext(patch.object(WasiSandbox, "_execute", return_value=SandboxResult("3")))
        self.store = Mock(read_limit=32, aread=AsyncMock(return_value="[1,2]"))
        self.store.get.return_value = SimpleNamespace(size_bytes=5, scope=ArtifactScope.AGENT)
        self.job = object()
        self.files = {"orders": "res_" + "a" * 32}

    def compute(self, backend):
        session = WorkspaceSession(Workspace(sandbox=backend), self.store, self.job)
        call = Invocation("reply", "call", "execute_python", "{}")
        return session.execute(call, "print(3)", self.files, "out.json", "agent")

    def assert_not_loaded(self):
        self.store.charge.assert_not_called()
        self.store.get.assert_not_called()
        self.store.aread.assert_not_awaited()
        self.guest.assert_not_awaited()

    async def test_full_queue_rejects_direct_and_tool_calls_cancelled_waiter_frees_space(self):
        backend = WasiSandbox(queue_limit=1)
        async with backend.reserve():
            first = asyncio.create_task(self.compute(backend))
            await asyncio.sleep(0)
            with self.assertRaisesRegex(SandboxError, "队列已满"):
                await backend.run("print(3)", {})
            with self.assertRaisesRegex(SandboxError, "队列已满"):
                await self.compute(backend)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            second = asyncio.create_task(self.compute(backend))
            await asyncio.sleep(0)
            self.assert_not_loaded()
            # 原始参数映射的后续变更不能替换等待中的文件。
            selected = self.files["orders"]
            self.files.clear()
        self.assertEqual((await second)["stdout"], "3")
        self.store.charge.assert_called_once_with(self.job, 32)
        self.store.aread.assert_awaited_once_with(self.job, selected)
        self.guest.assert_awaited_once_with("print(3)", {"orders": "[1,2]"})

    async def test_permission_checked_after_wait_and_failed_load_releases_slot(self):
        backend = WasiSandbox(queue_limit=1)
        async with backend.reserve():
            pending = asyncio.create_task(self.compute(backend))
            await asyncio.sleep(0)
            self.assert_not_loaded()
            self.store.get.side_effect = ArtifactError("文件已过期")
        with self.assertRaisesRegex(ArtifactError, "已过期"):
            await pending
        self.store.aread.assert_not_awaited()
        self.guest.assert_not_awaited()
        self.assertEqual(await backend.run("print(3)", {}), SandboxResult("3"))

    async def test_timeout_does_not_charge_or_leave_waiters(self):
        with patch.dict("os.environ", {
            "TEAM_SANDBOX": "wasi", "TEAM_PYTHON_CONCURRENCY": "1",
            "TEAM_PYTHON_QUEUE_LIMIT": "1", "TEAM_PYTHON_QUEUE_TIMEOUT": "0.02",
        }):
            backend = _workspace(SandboxSettings.from_env()).sandbox
        async with asyncio.timeout(2), backend.reserve():
            for _ in range(2):
                with self.assertRaisesRegex(SandboxError, "排队超时"):
                    await self.compute(backend)
        self.assert_not_loaded()
        self.assertEqual((await self.compute(backend))["stdout"], "3")

    async def test_no_wait_mode_and_single_use_reservations(self):
        backend = WasiSandbox(queue_limit=0)
        async with backend.reserve() as execute:
            with self.assertRaisesRegex(SandboxError, "队列已满"):
                await self.compute(backend)
            self.assert_not_loaded()
            with self.assertRaises(SandboxError):
                await asyncio.create_task(execute("pass", {}))
            await execute("pass", {})
            with self.assertRaises(SandboxError):
                await execute("pass", {})
        async with backend.reserve() as unused:
            pass
        with self.assertRaises(SandboxError):
            await unused("pass", {})
        self.guest.assert_awaited_once()

    def test_invalid_queue_settings(self):
        for kwargs in ({"queue_limit": -1}, {"queue_limit": True}, {"queue_timeout": 0},
                       {"queue_timeout": float("nan")}, {"queue_timeout": float("inf")}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                WasiSandbox(**kwargs)
