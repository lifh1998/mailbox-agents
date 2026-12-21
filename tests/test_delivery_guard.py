"""交付验收的端到端边界。脚本模型、临时 PostgreSQL 与本地假工具即可运行。"""

import asyncio
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock

from agentscope.message import TextBlock, ToolResultBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, ToolChunk

from core import AgentRole, MemberRegistration, TeamApp
from core.agents.mailbox import ASK_LEADER_TOOL, REPORT_TOOL
from core.agents.mailbox.evidence import DeliveryVerifier, confirmed_outcome, preflight_outcome
from core.domain.outcomes import CONFIRMED_FAILURE, Finding, MemberReport
from shipyard.reservation import ReservationTarget, ReservationTool, describe_reservation
from tests.model_fixtures import call_tools, tool_call
from tests.test_modes import ModeModel
from tests.support.postgres import TestStorage


class EvidenceTests(TestCase):
    def test_only_claims_of_success_require_proof_for_explicit_targets(self):
        store = Mock()
        store.load.return_value.get_reply_message.return_value = None
        job = Mock(kind="inbox", payload={"target": {"quantity": 10}}, resume_kind=None)
        for approvals, verify in ((frozenset({"reserve"}), None), (frozenset(), Mock()), (frozenset(), None)):
            gate = DeliveryVerifier(approvals, frozenset(), frozenset(), verify, None, None)
            for report in (MemberReport.ask("哪个版本？"), MemberReport.deliver("不支持", "blocked"),
                           MemberReport.deliver("执行失败", "failed")):
                self.assertEqual(gate.assess(store, job, report), (report, None))
            for status in ("completed", "no_change"):
                accepted, _ = gate.assess(store, job, MemberReport.deliver("目标达成", status))
                self.assertEqual(accepted.status, "blocked")
                self.assertNotIn("目标达成", accepted.content)
        job.payload = {}
        plain = MemberReport.deliver("说明")
        self.assertEqual(gate.assess(store, job, plain), (plain, None))

    def test_denial_text_is_not_a_verified_preflight_or_a_user_decision(self):
        result = ToolResultBlock(id="a", name="edit", state=ToolResultState.DENIED, output="目标已满足")
        denied = preflight_outcome(result, None, None)
        self.assertEqual(denied.status, "blocked")
        result.output = Finding(status="no_change", result="已核验").model_dump_json()
        unchanged = preflight_outcome(result, None, None)
        rejected = confirmed_outcome(False, result, None, None)
        self.assertEqual(MemberReport.from_outcomes([unchanged, unchanged]).status, "no_change")
        self.assertEqual(MemberReport.from_outcomes([unchanged, denied]).status, "blocked")
        self.assertEqual(MemberReport.from_outcomes([unchanged, rejected]).status, "rejected")

    def test_confirmed_business_failure_is_distinct_from_unknown_write(self):
        target = dict(work_order_id="WO-2402", material_code="PLATE-08", unit="块", quantity=10)
        error = ToolResultBlock(id="a", name="reserve", state=ToolResultState.ERROR,
                                output=json.dumps({"ok": False, "reason": "库存不足"}))
        unknown = confirmed_outcome(True, error, target, describe_reservation)
        self.assertEqual(unknown.state, "unconfirmed")
        self.assertNotIn("库存不足", unknown.render())
        error.metadata[CONFIRMED_FAILURE] = True
        failure = confirmed_outcome(True, error, target, describe_reservation)
        self.assertEqual(failure.state, "failed")
        self.assertIn("库存不足", failure.render())


class PlanDeliveryTests(IsolatedAsyncioTestCase):
    async def test_only_verified_mcp_responses_can_settle_a_write(self):
        target = ReservationTarget(work_order_id="wo-2401", material_code="plate-08", unit="块", quantity=10)
        args = target.model_dump(exclude={"unit"})
        write, preflight = Mock(), Mock()
        tool = ReservationTool(write, preflight, target)
        data = {"ok": True, "changed": False, "work_order_id": "WO-2401", "material": {
            "material_code": "PLATE-08", "unit": "块", "reserved": 10, "max_reservable_total": 28,
        }}
        for payload, state in (
            (data, ToolResultState.ERROR),
            ({**data, "material": {**data["material"], "unit": "根"}}, ToolResultState.RUNNING),
            ({"ok": False, "work_order_id": "WO-2402", "reason": "库存不足"}, ToolResultState.RUNNING),
            ({"ok": False, "reason": " "}, ToolResultState.RUNNING),
        ):
            with self.subTest(payload=payload, state=state):
                invalid = ToolChunk(content=[TextBlock(text=json.dumps(payload))], state=state)
                preflight.call = AsyncMock(return_value=invalid)
                decision = await tool.check_permissions(args)
                self.assertEqual(decision.behavior, PermissionBehavior.DENY)
                self.assertNotIn("no_change", decision.message)
                write.call = AsyncMock(return_value=invalid)
                result = await tool.call(**args)
                self.assertEqual(result.state, ToolResultState.ERROR)
                self.assertFalse(result.metadata[CONFIRMED_FAILURE])

    async def run_plan(self, first_call, *, preflight=False, approve=False):
        writes = []

        def reserve(work_order_id: str, material_code: str, quantity: int) -> str:
            """Reserve stock."""
            writes.append(quantity)
            return "saved"

        target = ReservationTarget(work_order_id="WO-2402", material_code="PLATE-08", unit="块", quantity=4)
        args = target.model_dump(exclude={"unit"})
        tool = FunctionTool(reserve, permission=PermissionDecision(behavior=PermissionBehavior.ASK, message="批准？"))
        if preflight:
            result = {"ok": True, "changed": False, "work_order_id": target.work_order_id, "material": {
                "material_code": target.material_code, "unit": "块", "reserved": 4, "max_reservable_total": 12,
            }}
            checker = AsyncMock()
            checker.call.return_value = ToolChunk(content=[TextBlock(text=json.dumps(result))])
            tool.mcp_name = "test"
            tool = ReservationTool(tool, checker, target)

        model = ModeModel()
        model.decisions = [{"action": "create", "steps": [
            dict(id="s1", title="处理预留", agent="Editor", instruction="预留 4 块", depends_on=[],
                 target=target.model_dump()),
            dict(id="s2", title="复查", agent="Editor", instruction="确认达标后再复查", depends_on=["s1"]),
        ]}]

        def respond(messages, tools):
            available = {schema["function"]["name"] for schema in tools}
            if "reserve" in available and not any(m.get_content_blocks("tool_result") for m in messages):
                return first_call(tool_call("reserve", **args))
            return call_tools(tool_call(REPORT_TOOL, content="已处理"))

        model.respond = respond
        with TemporaryDirectory() as tmp, closing(TestStorage(Path(tmp) / "jobs.db")) as store:
            role = Path(tmp) / "editor.md"
            role.write_text("---\ndescription: edit\n---\nReview.", encoding="utf-8")
            member = MemberRegistration(
                AgentRole("editor", "Editor", role), lambda _, job: [tool] if job.payload.get("target") else [],
                approval_tools=frozenset({"reserve"}),
            )
            async with TeamApp(members=(member,)).open(store, model) as team:
                request = await team.sessions.submit("chat", "预留并复查", mode="plan")
                async with asyncio.timeout(8):
                    while (view := team.sessions.get("chat")).busy:
                        if card := view.pending:
                            self.assertTrue(approve)
                            self.assertFalse(writes)
                            history = team.tasks.history("chat", request.root_job_id)
                            self.assertFalse(any(event.kind == "report" for event in history))
                            await team.interactions.approve("chat", card.reply_id, tool_call_id=card.tool_call_id)
                            approve = False
                        await asyncio.sleep(.01)
                self.assertFalse(approve)
                self.assertEqual(view.jobs[0].status, "succeeded", view.jobs[0].last_error)
                return store.plans.get(request.root_job_id).steps, writes

    async def test_missing_receipt_does_not_unlock_a_dependent_step(self):
        steps, writes = await self.run_plan(lambda _: call_tools(tool_call(REPORT_TOOL, content="已写入 4 块")))
        self.assertEqual([s.status for s in steps], ["blocked", "skipped"])
        self.assertNotIn("已写入", steps[0].result)
        self.assertEqual(writes, [])

    async def test_preflight_no_change_unlocks_dependent_step_without_writing(self):
        steps, writes = await self.run_plan(lambda write: call_tools(write), preflight=True)
        self.assertEqual([s.status for s in steps], ["completed", "completed"])
        self.assertEqual(steps[0].outcome, "no_change")
        self.assertNotIn("预检未通过", steps[0].result)
        self.assertEqual(writes, [])

    async def test_mixed_delivery_cannot_commit_early_even_across_approval(self):
        early = tool_call(REPORT_TOOL, content="提前交付")
        question = tool_call(ASK_LEADER_TOOL, question="提前提问")
        for scenario in (lambda write: call_tools(early, write), lambda write: call_tools(write, question)):
            with self.subTest(scenario=scenario):
                steps, writes = await self.run_plan(scenario, approve=True)
                self.assertEqual([s.status for s in steps], ["completed", "completed"])
                self.assertEqual(writes, [4])
                self.assertNotIn("提前", steps[0].result)
