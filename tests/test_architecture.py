"""模块依赖守卫。检查真实相对导入、包级转发，以及新进程的导入副作用。"""

import ast
import subprocess
import sys
from graphlib import TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("core", "app", "shipyard")


def dependencies(path: Path):
    package = ".".join(path.parent.relative_to(ROOT).parts)
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for name in node.names:
                yield name.name
        elif isinstance(node, ast.ImportFrom):
            name = resolve_name("." * node.level + (node.module or ""), package)
            if node.module:
                yield name
            else:
                for member in node.names:
                    yield name + "." + member.name


def belongs(module: str, prefixes: set[str]) -> bool:
    return any(module == prefix or module.startswith(prefix + ".") for prefix in prefixes)


def sources(package: str):
    for path in (ROOT / package).rglob("*.py"):
        module = ".".join(path.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__")
        yield module, set(dependencies(path))


class DependencyTests(TestCase):
    def test_framework_layers_and_feature_graph(self):
        allowed = {
            "contracts": {"contracts"},
            "sdk": {"contracts", "sdk"},
            "features": {"contracts", "sdk", "features"},
            "runtime": {"contracts", "sdk", "features", "runtime"},
            "team": {"contracts", "sdk", "features", "runtime", "team"},
            "adapters": {"contracts", "features", "adapters"},
        }
        graph = TopologicalSorter()
        for name, imports in sources("core"):
            if name == "core":
                continue  # 公开入口只供外部调用
            _, layer, *local = name.split(".")
            self.assertIn(layer, allowed, name)
            pure = layer == "contracts" or (layer == "features" and (
                local[:1] == ["session"] or local[-1:] in (["models"], ["ports"])
            ))
            for dep in imports:
                edge = f"{name} -> {dep}"
                self.assertFalse(belongs(dep, {"app", "shipyard", "main", "fastapi", "starlette", "sqlite3"}), edge)
                if pure or layer == "adapters":
                    self.assertFalse(belongs(dep, {"agentscope", "core.sdk"}) and name != "core.adapters.checkpoints", edge)
                if dep.split(".")[0] in {"psycopg", "psycopg_pool", "redis", "pymilvus", "milvus_lite", "wasi_python", "openai"}:
                    self.assertEqual(layer, "adapters", edge)
                self.assertNotEqual(dep, "core", edge)
                if not dep.startswith("core."):
                    continue
                if (name, dep) in {
                    ("core.team.assembly", "core.adapters.bus.memory"),
                    ("core.adapters.checkpoints", "core.sdk.checkpoints"),
                }:
                    continue
                target = dep.split(".")[1]
                self.assertIn(target, allowed[layer], edge)
                if layer == target == "features" and local:
                    other = dep.split(".")[2]
                    if local[0] != other:
                        graph.add(local[0], other)
        tuple(graph.static_order())  # 任意两个功能互相反向引用都将失败

    def test_application_and_business_are_separate(self):
        allowed = {
            "app": {"app.factory"},
            "app.api": {"app.api", "app.service", "core.contracts", "core.features.workspace.models"},
            "app.service": {"app.service", "core.contracts", "core.features.session", "core.features.workspace"},
            "app.settings": {"app.settings", "core.features.memory.models", "core.features.workspace.models"},
            "app.bootstrap": {"app.bootstrap", "app.settings", "app.service", "core"},
            "app.factory": {"app", "core"},
            "shipyard": {"shipyard", "core.contracts"},
        }
        for package in ("app", "shipyard"):
            for name, imports in sources(package):
                layer = "shipyard" if package == "shipyard" else ".".join(name.split(".")[:2])
                self.assertIn(layer, allowed, name)
                for dep in imports:
                    edge = f"{name} -> {dep}"
                    if layer == "shipyard" and dep == "core":
                        continue
                    if dep.split(".")[0] in (*PACKAGES, "main", "api", "service", "config", "bootstrap"):
                        self.assertTrue(belongs(dep, allowed[layer]), edge)
                    if layer != "app.bootstrap":
                        self.assertFalse(belongs(dep, {"redis", "psycopg", "psycopg_pool", "pymilvus"}), edge)
                    if layer not in {"app.api", "app.factory"}:
                        self.assertFalse(belongs(dep, {"fastapi", "starlette"}), edge)
                    if layer in {"app.api", "app.service", "app.settings"}:
                        self.assertFalse(belongs(dep, {"agentscope", "openai"}), edge)

    def test_service_and_domain_cold_import_without_host_or_sdk(self):
        subprocess.run(
            [sys.executable, "-B", "-c", """
import sys
import app.service
from core.features.memory.service import MemoryService
from core.features.mailbox.delivery import MailboxDelivery
from core.features.orchestration.models import Plan
forbidden = {"agentscope", "redis", "psycopg", "fastapi", "openai", "pymilvus",
             "app.factory", "app.bootstrap", "app.settings", "shipyard", "core.runtime"}
loaded = forbidden.intersection(sys.modules)
assert not loaded, loaded
"""], cwd=ROOT, check=True,
        )

    def test_mail_delivery_is_independent_of_persistence_and_agent_sdk(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        from core.contracts.jobs import JobConflict
        from core.features.mailbox import MailboxDelivery, OutgoingMail
        from core.features.mailbox.delivery import DeliveryJournal

        journal = Mock(spec=DeliveryJournal)
        journal.contains.return_value = False
        journal.count.return_value = 0
        journal.append.return_value = 7
        journal.schedule.return_value = SimpleNamespace(job_id="next", member_name="analyst")
        use_case = MailboxDelivery(journal)
        source = SimpleNamespace(conversation_id="session", root_job_id="root", is_assistance=False)
        mail = OutgoingMail("session::analyst", "leader", "check", "assign", assignment_no=1)
        self.assertTrue(use_case.deliver(source, mail, mode="react"))
        journal.schedule.assert_called_once_with(source, mail.dest, 7, {"assignment_no": 1})
        journal.contains.return_value = True
        self.assertFalse(use_case.deliver(source, mail, mode="react"))
        journal.append.assert_called_once()
        with self.assertRaises(JobConflict):
            use_case.deliver(source, OutgoingMail("other::analyst", "leader", "check", "other"), mode="plan")

    def test_checkpoint_codec_checks_ownership_and_accepts_legacy_json(self):
        from agentscope.state import AgentState

        from core.sdk.state_codec import StateCodec

        state = AgentState(session_id="room")
        self.assertEqual(StateCodec.decode(StateCodec.encode(state), "room"), state)
        with self.assertRaises(ValueError):
            StateCodec.decode(state.model_dump_json(), "another")
