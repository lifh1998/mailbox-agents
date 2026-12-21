"""跨层约束和最小可替换用例。测试不需要模型凭据。"""

import ast
import asyncio
import subprocess
import sys
from contextlib import aclosing, asynccontextmanager, closing
from importlib.util import resolve_name
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    package = ".".join(path.parent.relative_to(ROOT).parts)
    dependencies = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            dependencies.update(item.name for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            dependencies.add(module)
            dependencies.update(f"{module}.{item.name}" for item in node.names)
    return dependencies


class DependencyTests(TestCase):
    def test_domain_and_ports_load_without_execution_or_drivers(self):
        program = """
import sys
from core.domain import coordination, interactions, jobs, operations, outcomes, plan
from core.ports import bus, session, storage
assert not any(name in sys.modules for name in (
    'agentscope', 'psycopg', 'sqlite3', 'redis', 'fastapi', 'core.agents', 'core.team', 'core.adapters', 'core.runtime'
))
"""
        subprocess.run([sys.executable, "-B", "-c", program], check=True, cwd=ROOT)

    def test_each_kernel_layer_uses_only_its_declared_dependencies(self):
        allowed = {
            "domain": set(),
            "schemas": {"domain"},
            "ports": {"domain", "schemas"},
            "session": {"domain", "ports", "schemas"},
            "memory": {"domain", "ports"},
            "agents": {"domain", "ports", "schemas", "memory"},
            "adapters": {"domain", "ports", "schemas", "agents"},
            "runtime": {"domain", "ports", "schemas", "agents", "memory"},
            "team": {"domain", "ports", "schemas", "agents", "memory"},
        }
        for path in (ROOT / "core").rglob("*.py"):
            module = ".".join(path.relative_to(ROOT).with_suffix("").parts)
            if module == "core.__init__":
                continue
            layer = module.split(".")[1]
            self.assertIn(layer, allowed, module)
            targets = allowed[layer] | {layer}
            if module == "core.runtime.assembly":
                targets.add("session")
            if module == "core.team.app":
                targets.update({"runtime", "session"})
            for dependency in imports(path):
                if layer in {"domain", "schemas", "memory"}:
                    self.assertNotEqual(dependency.split(".")[0], "agentscope", module)
                if not dependency.startswith("core."):
                    continue
                target = dependency.split(".")[1]
                if layer == "runtime" and target == "adapters":
                    # 具体兼容入口和默认总线在下一个检查中逐一限定。
                    continue
                with self.subTest(module=module, dependency=dependency):
                    self.assertIn(target, targets)
                    if layer == "adapters" and target == "agents":
                        self.assertIn(dependency.split(".")[2], {"state", "messages"})

    def test_dependencies_point_inward(self):
        forbidden = {
            "core": {"api", "bootstrap", "service", "shipyard", "main", "fastapi", "config", "llm"},
            "service": {"api", "bootstrap", "config", "shipyard", "main", "fastapi", "sqlite3", "agentscope",
                        "core.agents", "core.runtime", "core.ports.storage", "core.team", "core.adapters"},
            "api": {"shipyard", "main", "sqlite3", "redis", "core.adapters", "core.runtime", "core.agents"},
            "bootstrap": {"api", "shipyard", "main", "fastapi", "sqlite3"},
            "shipyard": {"api", "main", "fastapi", "sqlite3", "redis", "core.adapters", "service", "bootstrap"},
        }
        # 只允许独立运行装配入口选择内存总线，以及旧驱动的公开导入路径。
        shims = {
            "core.runtime.assembly": "core.adapters.bus.memory",
            "core.runtime.__init__": "core.adapters.bus.memory",
            "core.runtime.bus": "core.adapters.bus.memory",
            "core.runtime.postgres_storage": "core.adapters.postgres",
            "core.runtime.redis_bus": "core.adapters.bus.redis",
        }
        use_cases = {"api.routes", "api.deps"}
        for package, rules in forbidden.items():
            for path in (ROOT / package).rglob("*.py"):
                name = ".".join(path.relative_to(ROOT).with_suffix("").parts)
                denied = rules.copy()
                denied.add("sqlite3")
                if not name.startswith("core.adapters.postgres.") and name != "bootstrap.resources":
                    denied.add("psycopg")
                if name not in {"bootstrap.resources", "core.adapters.bus.redis"}:
                    denied.add("redis")
                if name.startswith("core.") and not name.startswith("core.adapters."):
                    denied.add("core.adapters")
                if name in use_cases or package == "service" or name.startswith("core.session."):
                    denied.update({
                        "agentscope", "core.runtime", "core.agents", "core.team",
                        "core.adapters", "core.ports.storage", "bootstrap",
                    })
                with self.subTest(module=name):
                    for dependency in imports(path):
                        if name in shims and (
                            dependency == shims[name] or dependency.startswith(shims[name] + ".")
                        ):
                            continue
                        self.assertFalse(any(
                            dependency == prefix or dependency.startswith(prefix + ".") for prefix in denied
                        ), f"{name} -> {dependency}")

    def test_pure_use_cases_can_be_imported_without_loading_engine_or_adapters(self):
        program = """
import sys
from service import ChatService, SubscriptionService, TaskService
from core.session import SessionManager
from core.ports.session import JobRuntime
assert not any(name in sys.modules for name in (
    'agentscope', 'core.runtime.runner', 'core.adapters.postgres', 'redis', 'fastapi'
))
"""
        subprocess.run([sys.executable, "-B", "-c", program], check=True, cwd=ROOT)

    def test_team_sdk_does_not_import_the_host_or_application(self):
        program = """
import sys
from core import TeamApp
TeamApp()
assert not any(name in sys.modules for name in (
    'api', 'bootstrap', 'service', 'shipyard', 'config', 'fastapi', 'core.adapters.postgres', 'redis'
))
"""
        subprocess.run([sys.executable, "-B", "-c", program], check=True, cwd=ROOT)

    def test_legacy_imports_are_the_same_objects(self):
        from core import AgentScopeSessionManager, Operation
        from core import TeamApp as original_team
        from core.adapters.bus.memory import InMemoryConversationBus
        from core.adapters.bus.redis import RedisConversationBus, RedisWakeSignal
        from core.adapters.postgres import PostgreSQLStorage
        from core.domain.operations import Operation as DomainOperation
        from core.runtime import PostgreSQLStorage as public
        from core.runtime.bus import InMemoryConversationBus as old_bus
        from core.runtime.redis_bus import RedisConversationBus as old_redis
        from core.runtime.redis_bus import RedisWakeSignal as old_signal
        from core.runtime.postgres_storage import PostgreSQLStorage as legacy
        from core.session import SessionManager
        from service import ConversationService, ConversationUseCases, TeamApp

        self.assertIs(old_redis, RedisConversationBus)
        self.assertIs(old_signal, RedisWakeSignal)
        self.assertIs(Operation, DomainOperation)
        self.assertIs(old_bus, InMemoryConversationBus)
        self.assertIs(public, PostgreSQLStorage)
        self.assertIs(legacy, PostgreSQLStorage)
        self.assertIs(ConversationService, AgentScopeSessionManager)
        self.assertTrue(issubclass(ConversationService, ConversationUseCases))
        self.assertIs(TeamApp, original_team)
        self.assertIs(ConversationUseCases, SessionManager)


class ApplicationTests(IsolatedAsyncioTestCase):
    async def test_factory_owns_connection_creation_and_host_closes_it(self):
        from bootstrap.resources import open_resources
        from config import RuntimeSettings

        factory = Mock()
        with patch("bootstrap.resources._storage", side_effect=AssertionError("不应加载默认驱动")), patch(
            "bootstrap.resources.build_model",
        ) as model:
            model.return_value.client.close = AsyncMock()
            async with open_resources(RuntimeSettings(), storage_factory=factory) as result:
                self.assertIs(result.store, factory.return_value)
                factory.return_value.close.assert_not_called()
            factory.assert_called_once_with()
            factory.return_value.close.assert_called_once_with()
            model.return_value.client.close.assert_awaited_once()

    def test_runtime_settings_do_not_print_database_or_redis_credentials(self):
        from config import RuntimeSettings

        config = RuntimeSettings(database_url="postgresql://u:example@host/db", redis_url="redis://:example@host")
        self.assertNotIn("example", repr(config))

    async def test_team_facade_handles_clarification_and_history_without_a_web_host(self):
        from core import TeamApp
        from tests.support.postgres import TestStorage
        from core.schemas import Answer
        from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call

        def respond(messages, tools):
            if any(b.name == "ask_user" for m in messages for b in m.get_content_blocks("tool_result")):
                return text_response("Reviewing revision two.")
            return call_tools(tool_call("ask_user", question="Which revision?"))

        with TemporaryDirectory() as temp, closing(TestStorage(Path(temp) / "sdk.db")) as store:
            async with TeamApp().open(store, ScriptedModel(respond)) as team:
                async with aclosing(team.events.subscribe("docs")) as events, asyncio.timeout(10):
                    self.assertEqual((await anext(events))["type"], "snapshot")
                    turn = await team.sessions.submit(session_id="docs", message="Review", request_id="first")
                    async for event in events:
                        if event["type"] == "clarification":
                            break
                    question = team.sessions.get("docs").clarification
                    accepted = await team.interactions.answer("docs", Answer(
                        reply_id=question.reply_id, tool_call_id=question.tool_call_id, kind="text", value="two",
                    ))
                    self.assertEqual(accepted.root_job_id, turn.root_job_id)
                    async for event in events:
                        if team.tasks.get("docs", turn.root_job_id).status == "succeeded":
                            break
                self.assertEqual(team.sessions.get("docs").messages[-1].text, "Reviewing revision two.")
                self.assertTrue(team.tasks.history("docs", turn.root_job_id))
                self.assertIsNone(team.tasks.history("other", turn.root_job_id))
            self.assertEqual(store.get_job(turn.root_job_id).status, "succeeded")

    async def test_closing_one_client_leaves_other_streams_live(self):
        from core.adapters.bus.memory import InMemoryConversationBus
        from core.session.events import SessionEvents
        from service import SubscriptionService

        events = SessionEvents("Lead", lambda _: {"busy": False}, InMemoryConversationBus)
        self.addAsyncCleanup(events.close)
        service = SubscriptionService(events)
        bus = events.get_bus("docs")
        async with asyncio.timeout(5), aclosing(service.stream("docs", "", dict)) as live:
            cursor = (await anext(live))["id"]
            async with aclosing(service.stream("docs", "expired", dict)) as other:
                self.assertEqual((await anext(other))["type"], "snapshot")
                self.assertEqual(len(bus._subscribers), 2)
            self.assertEqual(len(bus._subscribers), 1)
            await bus.emit("progress", {"step": 1})
            update = await anext(live)
            self.assertEqual(update["data"], {"step": 1})
            async with aclosing(service.stream("docs", cursor, dict)) as resumed:
                self.assertEqual(await anext(resumed), update)
        self.assertFalse(bus._subscribers)

    async def test_application_releases_resources_when_member_startup_fails(self):
        from bootstrap.application import open_application
        from config import RuntimeSettings
        from core import TeamApp

        @asynccontextmanager
        async def broken_members():
            raise ValueError("member unavailable")
            yield ()

        with patch("bootstrap.resources._storage") as storage, patch("bootstrap.resources.build_model") as model:
            model.return_value.client.close = AsyncMock()
            with self.assertRaisesRegex(ValueError, "member unavailable"):
                async with open_application(TeamApp(load_members=broken_members), settings=RuntimeSettings()):
                    self.fail("startup failed")
            model.return_value.client.close.assert_awaited_once()
            storage.return_value.close.assert_called_once_with()

    def test_session_and_job_views_only_include_public_plan_fields(self):
        from tests.support.postgres import TestStorage
        from core.domain.plan import Plan, Step
        from core.session.queries import SessionQueries

        with TemporaryDirectory() as temp, closing(TestStorage(Path(temp) / "plan.db")) as store:
            job = store.enqueue_message("docs", "review", None, "plan")
            plan = Plan(steps=[Step(
                id="s1", title="Review", agent="Editor", instruction="internal",
                result="tool output", supplement="assignment details",
            )])
            with store.transaction():
                store.plans.save(job.root_job_id, plan)
            state = Mock(reply_id=None)
            state.messages.return_value = []
            queries = SessionQueries(store, lambda key: state)
            view = queries.get_job("docs", job.root_job_id)
            self.assertEqual(queries.snapshot("docs")["jobs"][0]["plan"], view.plan)
            self.assertEqual(set(view.plan["steps"][0]), {
                "id", "title", "agent", "depends_on", "review_required", "status", "round", "question", "outcome",
            })
            self.assertEqual(store.plans.get(job.root_job_id), plan)

    async def test_use_cases_notify_after_commit_without_an_agent(self):
        from core.adapters.bus.memory import InMemoryConversationBus
        from tests.support.postgres import TestStorage
        from core.domain.jobs import JobConflict
        from core.ports.session import JobRuntime
        from core.session import SessionConflict, SessionManager
        from core.session.events import SessionEvents
        from core.session.queries import SessionQueries

        with TemporaryDirectory() as temp, closing(TestStorage(Path(temp) / "jobs.db")) as store:
            runtime = Mock(spec=JobRuntime)
            calls = []

            async def notified():
                # 用第二条连接检查，确保通知发生时写事务已经提交。
                with closing(TestStorage(store.path)) as reader:
                    calls.append([item.status for item in reader.session_jobs("docs", roots=True)])

            runtime.notify = AsyncMock(side_effect=notified)
            snapshot = Mock(reply_id=None, waiting=False)
            snapshot.messages.return_value = []
            queries = SessionQueries(store, lambda key: snapshot)
            events = SessionEvents("Leader", queries.snapshot, InMemoryConversationBus)
            service = SessionManager(store, runtime, queries, events)
            try:
                first = await service.ask("docs", "review", mode="plan", request_id="once")
                self.assertEqual(calls, [["queued"]])
                with self.assertRaises(SessionConflict):
                    await service.ask("docs", "conflict")
                with self.assertRaises(JobConflict):
                    await service.ask("docs", "changed", request_id="once")
                self.assertIsNone(await service.cancel("other", first.root_job_id))
                self.assertIsNone(service.job_events("other", first.root_job_id))
                self.assertEqual(len(calls), 1)
                await service.cancel("docs", first.root_job_id)
                self.assertEqual(calls, [["queued"], ["cancelled"]])
                runtime.request_stop.assert_called_once_with()
            finally:
                await service.shutdown()
            runtime.shutdown.assert_awaited_once()

    async def test_failed_push_still_wakes_committed_job_and_allows_idempotent_retry(self):
        from tests.support.postgres import TestStorage
        from core.ports.session import JobRuntime
        from core.session import SessionManager
        from core.session.events import SessionEvents
        from core.session.queries import SessionQueries

        with TemporaryDirectory() as temp, closing(TestStorage(Path(temp) / "jobs.db")) as store:
            runtime = Mock(spec=JobRuntime)
            events = Mock(spec=SessionEvents)
            events.publish.side_effect = [ConnectionError("push unavailable"), None]
            sessions = SessionManager(store, runtime, SessionQueries(store, lambda _: Mock(waiting=False)), events)
            try:
                with self.assertRaisesRegex(ConnectionError, "push unavailable"):
                    await sessions.submit("docs", "review", request_id="once")
                runtime.notify.assert_awaited_once()
                saved, = store.session_jobs("docs", roots=True)
                retried = await sessions.submit("docs", "review", request_id="once")
                self.assertEqual(retried.root_job_id, saved.root_job_id)
                self.assertEqual(len(store.session_jobs("docs", roots=True)), 1)
            finally:
                await sessions.shutdown()

    async def test_model_setup_failure_closes_storage(self):
        from bootstrap.resources import open_resources
        from config import RuntimeSettings

        with patch("bootstrap.resources._storage") as storage, patch(
            "bootstrap.resources.build_model", side_effect=ValueError("model unavailable"),
        ):
            with self.assertRaisesRegex(ValueError, "model unavailable"):
                async with open_resources(RuntimeSettings()):
                    self.fail("startup failed")
            storage.return_value.close.assert_called_once_with()

    async def test_redis_probe_failure_releases_client_before_opening_database(self):
        from redis.exceptions import ConnectionError as RedisConnectionError

        from bootstrap.resources import open_resources
        from config import RuntimeSettings

        client = AsyncMock()
        client.ping.side_effect = RedisConnectionError("not available")
        with patch("redis.asyncio.Redis.from_url", return_value=client), patch(
            "bootstrap.resources._storage",
        ) as storage:
            with self.assertRaisesRegex(RuntimeError, "Redis"):
                async with open_resources(RuntimeSettings(bus="redis")):
                    self.fail("startup failed")
            client.aclose.assert_awaited_once()
            storage.assert_not_called()
