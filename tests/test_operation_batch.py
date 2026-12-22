"""用实际船厂工具重放审批案例。模型只负责复现当时的错误决策。"""

import asyncio
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from agentscope.message import ToolResultState
from agentscope.model import StructuredResponse

from core.agents.mailbox import ASK_REQUESTER_TOOL, ASK_TOOL, letter_text
from core.domain.operations import OperationBatch
from core.schemas import Answer
from core.team.strategies.plan import PlanDraft
from core.team.strategies.react import LeaderPlan
from shipyard.team import RESERVE, STATUS, reservation_operation, shipyard
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage

ORDER = "WO-2403"
MATERIAL = "物料管理员"
CODES = ("PROFILE-12", "WIRE-12")


def goals(quantities):
    return [
        dict(work_order_id=ORDER, material_code=code, quantity=qty, unit=unit)
        for code, qty, unit in zip(CODES, quantities, ("根", "盘"), strict=True)
    ]


class BatchModel(ScriptedModel):
    """没有收尾约束时，Leader 每收到一封信就换编号复核，最多四次。"""

    def __init__(self):
        super().__init__(self.respond_to_mail)
        self.targets = []
        self.clarify = False
        self.explicit_review = False
        self.rechecks = 0
        self.separate_delivery = True

    async def generate_structured_output(self, messages, structured_model, **kwargs):
        if structured_model is PlanDraft:
            return StructuredResponse(content={"action": "create", "steps": [
                dict(id=f"s{i}", title=t["material_code"], agent=MATERIAL, instruction="设置预留", target=t,
                     depends_on=[], separate_delivery=self.separate_delivery) for i, t in enumerate(self.targets, 1)
            ]})
        if structured_model is LeaderPlan:
            if self.clarify and not any(b.name == "ask_user" for m in messages for b in m.get_content_blocks("tool_result")):
                return StructuredResponse(content={"action": "clarify", "clarification": {"question": "各预留多少？"}})
            work = [dict(to=MATERIAL, brief=f"单独办理 {t['material_code']}", target=t, assignment_no=i,
                         separate_delivery=self.separate_delivery, review_required=self.explicit_review)
                    for i, t in enumerate(self.targets, 1)]
            return StructuredResponse(content={"action": "delegate", "assignments": work or [
                {"to": MATERIAL, "brief": "重新查询 WO-2403"}
            ]})
        return await super().generate_structured_output(messages, structured_model, **kwargs)

    def respond_to_mail(self, messages, tools):
        names = {t["function"]["name"] for t in tools}
        letters = [letter_text(b) for m in messages for b in m.get_content_blocks("hint") if b.source]
        results = {b.name: b for m in messages for b in m.get_content_blocks("tool_result")}
        if ASK_REQUESTER_TOOL in names:
            if STATUS not in results:
                return call_tools(tool_call(STATUS, work_order_id=ORDER))
            if RESERVE not in names:
                return text_response("已查询实际预留。")
            if RESERVE not in results:
                target = next(t for t in self.targets if t["material_code"] in letters[-1])
                return call_tools(tool_call(RESERVE, **{k: v for k, v in target.items() if k != "unit"}))
            if results[RESERVE].state == ToolResultState.DENIED:
                return text_response(json.dumps({
                    "content": "审批被拒，未创建预留、未提交审批。", "status": "failed",
                }, ensure_ascii=False))
            return text_response("成员称预留完成。")
        if not tools and "汇总阶段" not in messages[0].get_text_content():
            return text_response('{"title":"调整预留","summary":"请核对本次变更。"}')
        if not self.targets:
            return text_response("已复查。")
        if self.explicit_review:
            if not self.rechecks:
                self.rechecks += 1
                return call_tools(tool_call(ASK_TOOL, to=MATERIAL, brief="用户明确要求独立复查", assignment_no=2))
            return text_response("已按要求复查。" if len(letters) == 2 else "等待复查。")
        if ASK_TOOL in names and self.clarify and 0 < len(letters) <= 4 and self.rechecks < len(letters):
            brief = ("复核第二项", "检查所有物料", "是否有变化", "确认最新状态")[self.rechecks]
            self.rechecks += 1
            return call_tools(tool_call(ASK_TOOL, to=MATERIAL, brief=brief, assignment_no=2+self.rechecks))
        return text_response("审批被拒，未提交审批。")


class GroupedModel(BatchModel):
    """Leader 明确给同一成员多个独立目标。成员的业务调用仍走 SDK 权限和真实 MCP。"""

    def __init__(self, quantities=(10, 12)):
        super().__init__()
        self.targets = [
            dict(work_order_id=order, material_code="PLATE-08", quantity=qty, unit="块")
            for order, qty in zip(("WO-2401", "WO-2402"), quantities, strict=True)
        ]

    async def generate_structured_output(self, messages, structured_model, **kwargs):
        if structured_model is PlanDraft:
            return StructuredResponse(content={"action": "create", "steps": [
                dict(id="plates", title="两份钢板预留", agent=MATERIAL, instruction="依次办理", targets=self.targets,
                     depends_on=[]),
            ]})
        if structured_model is LeaderPlan:
            return StructuredResponse(content={"action": "delegate", "assignments": [
                dict(to=MATERIAL, brief="依次办理两项独立预留", targets=self.targets),
            ]})
        return await super().generate_structured_output(messages, structured_model, **kwargs)


class OperationBatchTests(IsolatedAsyncioTestCase):
    def test_resource_identity_matches_mcp_normalization(self):
        first = dict(work_order_id="WO-2401", material_code="PLATE-08", unit="块", quantity=10)
        second = dict(first, work_order_id=" wo-2401 ", material_code="plate-08", quantity=12)
        with self.assertRaisesRegex(ValueError, "重复资源"):
            OperationBatch.build("job", [first, second], reservation_operation, frozenset({RESERVE}))

    async def test_stock_change_does_not_cancel_an_independent_step(self):
        model = BatchModel()
        model.targets = [
            dict(work_order_id="WO-2401", material_code="PLATE-08", quantity=28, unit="块"),
            dict(work_order_id="WO-2401", material_code="PROFILE-12", quantity=3, unit="根"),
        ]
        with TemporaryDirectory() as tmp, closing(TestStorage(Path(tmp) / "stock.db")) as store:
            async with shipyard.open(store, model) as team, asyncio.timeout(20):
                inventory, reserve = team.members[1].tools(None, None)
                job = await team.sessions.submit("stock", "两项预留分别处理", mode="plan")
                decisions = []
                while (view := team.sessions.get("stock")).busy:
                    if card := view.pending:
                        if not decisions:
                            # 第二张工单在第一项等待审批时占用了余量。
                            await reserve.call(work_order_id="WO-2402", material_code="PLATE-08", quantity=12)
                        self.assertNotIn(card.tool_call_id, decisions)
                        decisions.append(card.tool_call_id)
                        await team.interactions.approve("stock", card.reply_id, tool_call_id=card.tool_call_id)
                    await asyncio.sleep(.01)
                steps = view.jobs[0].plan["steps"]
                self.assertEqual([step["status"] for step in steps], ["failed", "completed"])
                self.assertEqual(len(decisions), 2)
                events = team.sessions.job_events("stock", job.root_job_id)
                self.assertTrue(any(e.kind == "report" and "库存不足" in e.content for e in events))
                data = await inventory.call(work_order_id="WO-2401")
                items = json.loads(data.content[0].text)["materials"]
                self.assertEqual({x["material_code"]: x["reserved"] for x in items},
                                 {"PLATE-08": 0, "PROFILE-12": 3})

    async def run_group(self, mode, quantities=(10, 12), *, split_draft=False):
        model = GroupedModel(quantities)
        if split_draft:
            split = BatchModel()
            split.targets = model.targets
            split.separate_delivery = False
            model = split
        with TemporaryDirectory() as tmp, closing(TestStorage(Path(tmp) / "group.db")) as store:
            async with shipyard.open(store, model) as team:
                session = "plates"
                task = await team.sessions.submit(session, "两份预留，一次交付，分别审批", mode=mode)
                cards = []
                async with asyncio.timeout(12):
                    while (view := team.sessions.get(session)).busy:
                        if p := view.pending:
                            self.assertEqual(len(p.plans), 1)
                            self.assertLess(len(cards), 2)
                            cards.append(p)
                            method = team.interactions.approve if "WO-2402" in p.plans[0] else team.interactions.reject
                            receipt = await method(session, p.reply_id, tool_call_id=p.tool_call_id)
                            self.assertEqual(receipt.root_job_id, task.root_job_id)
                        await asyncio.sleep(.01)
                self.assertEqual(view.jobs[0].status, "succeeded", view.jobs[0])
                events = team.sessions.job_events(session, task.root_job_id)
                self.assertEqual(sum(e.kind == "assignment" for e in events), 1)
                self.assertEqual(sum(e.kind == "report" for e in events), 1)
                self.assertEqual(sum(e.kind == "decision" for e in events), len(cards))
                members = [j for j in store.session_jobs(session) if j.is_member]
                self.assertEqual(len(members), 1)
                self.assertEqual(len(store.interactions.for_job(members[0].job_id)), len(cards))
                if mode == "plan":
                    self.assertEqual(len(view.jobs[0].plan["steps"]), 1)
                inventory = team.members[1].tools(None, None)[0]
                for order, expected in (("WO-2401", 0), ("WO-2402", 12)):
                    response = await inventory.call(work_order_id=order)
                    line = next(m for m in json.loads(response.content[0].text)["materials"]
                                if m["material_code"] == "PLATE-08")
                    self.assertEqual((line["reserved"], line["available"]), (expected, 20))
                summary = view.messages[-1].text
                self.assertIn("WO-2401", summary)
                self.assertIn("WO-2402", summary)
                self.assertIn("实际已预留 12 块", summary)
                return cards, summary

    async def test_grouped_approvals_in_both_modes(self):
        for mode in ("react", "plan"):
            with self.subTest(mode=mode):
                (a, b), answer = await self.run_group(mode)
                self.assertEqual(a.reply_id, b.reply_id)
                self.assertNotEqual(a.tool_call_id, b.tool_call_id)
                self.assertIn("WO-2401", a.plans[0])
                self.assertIn("WO-2402", b.plans[0])
                self.assertIn("用户已拒绝", answer)

    async def test_two_single_targets_in_first_draft_share_one_assignment(self):
        for mode in ("react", "plan"):
            with self.subTest(mode=mode):
                (a, b), _ = await self.run_group(mode, split_draft=True)
                self.assertEqual(a.reply_id, b.reply_id)

    async def test_grouped_preflight_denial_skips_only_that_target(self):
        (card,), answer = await self.run_group("plan", (1000, 12))
        self.assertIn("WO-2402", card.plans[0])
        self.assertIn("未提交审批", answer)
        self.assertNotIn("用户已拒绝", answer)

    async def drive(self, team, model, user, decisions, mode="react"):
        sessions = team.sessions
        start = len(sessions.get("batch").messages)
        task = await sessions.submit("batch", user, mode=mode)
        seen = set()
        async with asyncio.timeout(20):
            while (view := sessions.get("batch")).busy:
                if (q := view.clarification) and q.tool_call_id not in seen:
                    self.assertTrue(model.clarify)
                    seen.add(q.tool_call_id)
                    await team.interactions.answer("batch", Answer(
                        reply_id=q.reply_id, tool_call_id=q.tool_call_id, kind="text",
                        value="WO-2403，PROFILE-12 总量 21 根、WIRE-12 总量 8 盘，分别审批。",
                    ))
                if (p := view.pending) and (p.reply_id, p.tool_call_id) not in seen:
                    seen.add((p.reply_id, p.tool_call_id))
                    code, = [c for c in CODES if c in p.plans[0]]
                    method = team.interactions.approve if decisions.pop(code) else team.interactions.reject
                    await method("batch", p.reply_id, tool_call_id=p.tool_call_id)
                await asyncio.sleep(.01)
        self.assertFalse(decisions)
        self.assertEqual(view.jobs[0].status, "succeeded", view.jobs[0])
        events = sessions.job_events("batch", task.root_job_id)
        expected = (len(model.targets) or 1) + int(model.explicit_review)
        self.assertEqual(sum(e.kind == "assignment" for e in events), expected)
        self.assertEqual(sum(e.kind == "report" for e in events), expected)
        self.assertEqual(sum(e.kind == "decision" for e in events), len(model.targets))
        self.assertEqual(sum(e.kind == "tool_call" and e.name == STATUS for e in events), expected)
        public = "\n".join(m.text for m in view.messages[start:] if m.role != "user")
        self.assertNotIn("未提交审批", public)
        self.assertNotIn("未提交审批", "\n".join(
            e.content for e in events if e.kind == "report" or (e.kind == "text" and e.actor == "Leader")
        ))
        return view.messages[-1].text, events

    async def stock(self, team):
        status, _ = team.members[1].tools(None, None)
        result = await status.call(work_order_id=ORDER)
        return {m["material_code"]: m["reserved"] for m in json.loads(result.content[0].text)["materials"]}

    async def test_react_reject_reauthorize_and_recheck(self):
        model = BatchModel()
        with TemporaryDirectory() as tmp, closing(TestStorage(Path(tmp) / "test.db")) as store:
            async with shipyard.open(store, model) as team:
                model.targets = goals((42, 15))
                answer, events = await self.drive(team, model, "分别预留 42 根、15 盘。", dict.fromkeys(CODES, False))
                self.assertEqual(answer.count("用户已拒绝"), 2)
                self.assertIn("未执行", answer)
                # 两次原始模型说法可在专家日志追溯，正式回信以用户决定及执行凭据为准。
                self.assertEqual(sum(e.kind == "text" and e.actor == MATERIAL and "未提交审批" in e.content
                                     for e in events), 2)
                self.assertTrue(all("用户已拒绝" in e.content for e in events if e.kind == "report"))
                self.assertEqual(await self.stock(team), dict.fromkeys(CODES, 0))
                model.targets = []
                await self.drive(team, model, "重新查一下这两项现在各预留多少。", {})
                model.targets = goals((21, 8))
                model.clarify = True
                answer, events = await self.drive(team, model, "重新预留呢，预留少一些", dict.fromkeys(CODES, True))
                self.assertEqual(model.rechecks, 0)
                self.assertIn("21 根", answer)
                self.assertIn("8 盘", answer)
                self.assertEqual(sum(e.kind == "tool_result" and e.name == RESERVE
                                     and e.content.startswith("success") for e in events), 2)
                self.assertEqual(await self.stock(team), dict(zip(CODES, (21, 8))))
                model.targets, model.clarify = [], False
                await self.drive(team, model, "再查一遍这张工单。", {})

    async def test_react_no_unrequested_followups_after_clarification(self):
        model = BatchModel()
        model.clarify = True
        model.targets = goals((21, 8))
        with TemporaryDirectory() as tmp, closing(TestStorage(Path(tmp) / "test.db")) as store:
            async with shipyard.open(store, model) as team:
                await self.drive(team, model, "重新预留呢，预留少一些", dict.fromkeys(CODES, True))
                self.assertEqual(model.rechecks, 0)
                self.assertEqual(await self.stock(team), dict(zip(CODES, (21, 8))))

    async def test_plan_mixed_decisions(self):
        model = BatchModel()
        model.targets = goals((21, 8))
        with TemporaryDirectory() as tmp, closing(TestStorage(Path(tmp) / "test.db")) as store:
            async with shipyard.open(store, model) as team:
                answer, _ = await self.drive(team, model, "分别办理两项。", dict(zip(CODES, (True, False))), "plan")
                self.assertEqual(await self.stock(team), dict(zip(CODES, (21, 0))))
                self.assertIn("21 根", answer)
                self.assertEqual(answer.count("用户已拒绝"), 1)
                self.assertIn("WIRE-12", answer)
                self.assertIn("未执行", answer)

    async def test_requested_independent_followup_stays_available(self):
        model = BatchModel()
        model.targets = goals((21, 8))[:1]
        model.explicit_review = True
        with TemporaryDirectory() as tmp, closing(TestStorage(Path(tmp) / "test.db")) as store:
            async with shipyard.open(store, model) as team:
                answer, _ = await self.drive(team, model, "预留 21 根，完成后独立复查一次。", {CODES[0]: True})
                self.assertEqual(answer, "已按要求复查。")
                self.assertEqual(model.rechecks, 1)
