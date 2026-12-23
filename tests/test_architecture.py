"""保护内核分层与外部依赖方向。"""

import ast
from importlib.util import resolve_name
from pathlib import Path
from unittest import TestCase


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
    def test_each_kernel_layer_uses_only_its_declared_dependencies(self):
        allowed = {
            "domain": set(),
            "schemas": {"domain"},
            "ports": {"domain", "schemas"},
            "session": {"domain", "ports", "schemas"},
            "memory": {"domain", "ports"},
            "mailbox": {"domain", "ports"},
            "agents": {"domain", "ports", "schemas", "memory"},
            "adapters": {"domain", "ports", "schemas", "agents", "mailbox"},
            "runtime": {"domain", "ports", "schemas", "agents", "memory"},
            "orchestration": {"domain", "ports", "schemas", "agents", "memory"},
            "team": {"domain", "ports", "schemas", "agents", "memory", "orchestration"},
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
                if layer in {"domain", "schemas", "memory", "mailbox"}:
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
                        self.assertIn(dependency.split(".")[2], {"state", "messages", "message_projection", "state_codec"})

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
                        "agentscope", "core.runtime", "core.agents", "core.team", "core.orchestration",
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


    def test_mail_delivery_is_independent_of_persistence_and_agent_sdk(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        from core.domain.jobs import JobConflict
        from core.mailbox import MailboxDelivery, OutgoingMail
        from core.mailbox.delivery import DeliveryJournal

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

        from core.agents.state_codec import StateCodec

        state = AgentState(session_id="room")
        self.assertEqual(StateCodec.decode(StateCodec.encode(state), "room"), state)
        with self.assertRaises(ValueError):
            StateCodec.decode(state.model_dump_json(), "another")
