"""WASI 隔离、输入输出边界与取消语义。真实测试使用本地 wheel 内的运行时。"""

import asyncio
import json
import os
import sys
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch

from core.adapters.sandbox import WasiSandbox
from core.ports.sandbox import SandboxError, SandboxResult


def completed(stdout=b"", stderr=b""):
    return SimpleNamespace(stdout=stdout, stderr=stderr, exit_code=0, trapped=None, truncated=())


class SandboxContractTests(IsolatedAsyncioTestCase):
    async def test_missing_dependency_and_runtime_error_fail_closed(self):
        guest = SimpleNamespace(run_async=AsyncMock(side_effect=OSError("private backend details")))
        with patch.dict(sys.modules, {"wasi_python": guest}):
            with patch.object(WasiSandbox, "available", return_value=False):
                with self.assertRaisesRegex(SandboxError, "不可用"):
                    await WasiSandbox().run("print(1)", {})
                guest.run_async.assert_not_called()
            with patch.object(WasiSandbox, "available", return_value=True):
                with self.assertRaises(SandboxError) as caught:
                    await WasiSandbox().run("print(1)", {})
                self.assertNotIn("private", str(caught.exception))

    async def test_limits_are_enforced_before_call_and_inputs_are_not_code(self):
        backend = WasiSandbox(input_bytes=128)
        guest = SimpleNamespace(run_async=AsyncMock(return_value=completed()))
        with patch.dict(sys.modules, {"wasi_python": guest}), patch.object(backend, "available", return_value=True):
            for code, inputs in [("", {}), ("x" * 32769, {}), ("pass", {"a": "中" * 60}), ("pass", {"x": 1})]:
                with self.subTest(inputs=inputs), self.assertRaises(SandboxError):
                    await backend.run(code, inputs)
            guest.run_async.assert_not_called()
            payload = {"source": "print('untrusted-data')"}
            await backend.run("print(inputs)", payload)
            args, kwargs = guest.run_async.call_args
            self.assertNotIn("untrusted-data", args[0][1])
            self.assertEqual(json.loads(kwargs["stdin"]), payload)
            self.assertFalse(any(kwargs[name] for name in ("root", "grants", "mounts", "host", "tools", "env")))

    async def test_slot_is_released_on_cancellation_without_starting_queued_work(self):
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def execute(*args, **kwargs):
            if started.is_set():
                self.assertTrue(stopped.is_set())
                return completed(b"ok")
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                stopped.set()

        runner = WasiSandbox(max_concurrency=1)
        guest = SimpleNamespace(run_async=AsyncMock(side_effect=execute))
        with patch.dict(sys.modules, {"wasi_python": guest}), patch.object(runner, "available", return_value=True):
            async with asyncio.timeout(5):
                first = asyncio.create_task(runner.run("pass", {}))
                await started.wait()
                second = asyncio.create_task(runner.run("pass", {}))
                await asyncio.sleep(0)
                self.assertEqual(guest.run_async.call_count, 1)
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
                self.assertEqual(await second, SandboxResult("ok"))


@skipUnless(WasiSandbox.available(), "Install requirements-sandbox.txt to test WASI")
class WasiSandboxTests(IsolatedAsyncioTestCase):
    async def test_guest_only_observes_authorized_inputs_and_is_fresh(self):
        runner = WasiSandbox()
        source = """
import json, os, sys
rows = json.loads(inputs['orders'])
emit([sys.platform, os.environ.get("MAILBOX_TEST_SENTINEL"), os.path.exists(inputs['path']), sum(rows)])
print('统计完成')
"""
        with patch.dict(os.environ, MAILBOX_TEST_SENTINEL="private"):
            result = await runner.run(source, {"orders": "[1,2,3]", "path": __file__})
        self.assertEqual(json.loads(result.output), ["wasi", None, False, 6])
        self.assertEqual(result.stdout, "统计完成\n")
        self.assertEqual(await runner.run("print('rows' in globals()); emit('报告')", {}),
                         SandboxResult("False\n", "报告"))

    async def test_pandas_runs_in_the_guest(self):
        result = await WasiSandbox(timeout_seconds=30).run(
            "import json, pandas as pd\nemit(pd.DataFrame(json.loads(inputs['table'])).sum().tolist())",
            {"table": '[{"x":3},{"x":4}]'},
        )
        self.assertEqual(json.loads(result.output), [7])

    async def test_cancel_stops_a_running_guest_and_releases_its_slot(self):
        runner = WasiSandbox(timeout_seconds=20)
        await runner.run("pass", {})  # 首次编译不计入取消响应时间。
        task = asyncio.create_task(runner.run("while True: pass", {}))
        await asyncio.sleep(.2)
        async with asyncio.timeout(5):
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(await runner.run("emit(7)", {}), SandboxResult("", "7"))

    async def test_traps_invalid_output_and_nonzero_exit_do_not_return_partial_data(self):
        runner = WasiSandbox(timeout_seconds=.6, memory_bytes=128 * 1024 * 1024, output_bytes=2048)
        for program in (
            "while True: pass",
            "print('a' * 3000)",
            "emit('b' * 3000)",
            "emit('c' * 1400); print('d' * 1300)",
            "data = bytearray(256 * 1024 * 1024)",
            "emit(b'binary')",
            "import socket; socket.socket()",
            "open('/test.txt', 'w')",
            "import sys; sys.stdout.buffer.write(bytes([255, 0]))",
            "emit(1); emit(2)",
            "emit('partial'); raise ValueError('private detail')",
        ):
            with self.subTest(program=program):
                with self.assertRaises(SandboxError) as failed:
                    await runner.run(program, {})
                self.assertNotIn("private", str(failed.exception))
                self.assertNotIn("partial", str(failed.exception))
        self.assertEqual(await runner.run("print(3)", {}), SandboxResult("3\n"))
