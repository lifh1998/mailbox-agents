"""真实船厂 MCP、只读协助和用户审批。"""

import asyncio
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from agentscope.message import HintBlock, ToolResultState
from agentscope.permission import PermissionBehavior

from core import create_team_service
from core.contracts.identity import member_key
from core.contracts.sessions import Decision
from core.features.assistance.models import ASK_REQUESTER_TOOL, ASSIST_TOOL
from core.features.mailbox.tools import ASK_TOOL
from core.sdk.messages import letter_text
from shipyard.team import LIST, ORDER, RESERVE, STATUS, approval_preview, load_members, shipyard
from tests.support.model import ScriptedModel, _result_text, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage

ORDER_ID = "WO-2401"


PLATE = {"work_order_id": ORDER_ID, "material_code": "PLATE-08"}


async def invoke(tool, **params):
    chunk = await tool.call(**params)
    return json.loads(chunk.content[0].text)


async def steel(status):
    data = await invoke(status, work_order_id=ORDER_ID)
    return next(line for line in data["materials"] if line["material_code"] == PLATE["material_code"])


class ShipyardTests(IsolatedAsyncioTestCase):
    async def test_preflight_blocks_invalid_and_unchanged_reservations(self):
        async with load_members() as (_, material):
            status, reserve = material.tools(None, None)
            original = await steel(status)
            self.assertEqual(original["max_reservable_total"], 28)
            for target in [
                {**PLATE, "quantity": 0}, {**PLATE, "quantity": 29}, {**PLATE, "quantity": 40},
                {**PLATE, "work_order_id": "WO-2402", "quantity": 4},
                {**PLATE, "work_order_id": "WO-2402", "quantity": 13},
                {**PLATE, "work_order_id": "WO-2403", "quantity": 1},
                {**PLATE, "work_order_id": "WO-9999", "quantity": 1},
            ]:
                with self.subTest(target=target):
                    decision = await reserve.check_permissions(target)
                    self.assertEqual(decision.behavior, PermissionBehavior.DENY)
                    self.assertIn("未提交审批", decision.message)
            self.assertEqual(await steel(status), original)

    async def test_stock_may_change_while_approval_is_pending(self):
        async with load_members() as (_, material):
            status, reserve = material.tools(None, None)
            target = {**PLATE, "quantity": 28}
            self.assertEqual((await reserve.check_permissions(target)).behavior, PermissionBehavior.ASK)
            self.assertEqual((await steel(status))["reserved"], 0)
            other = {**PLATE, "work_order_id": "WO-2402", "quantity": 12}
            self.assertTrue((await invoke(reserve, **other))["changed"])
            receipt = await reserve.call(**target)
            self.assertFalse(json.loads(receipt.content[0].text)["ok"])
            self.assertEqual(receipt.state, ToolResultState.ERROR)
            line = await steel(status)
            self.assertEqual((line["reserved"], line["max_reservable_total"]), (0, 20))
            self.assertEqual((await reserve.check_permissions(target)).behavior, PermissionBehavior.DENY)

    async def test_member_approval_and_rejection(self):
        async with load_members() as members:
            production, material = members
            status, _ = material.tools(None, None)

            def respond(messages, tools):
                available = {schema["function"]["name"] for schema in tools}
                results = {b.name: b for m in messages for b in m.get_content_blocks("tool_result")}
                if not tools:
                    return text_response('{"title":"确认预留？","summary":"更新工单的钢板预留量。"}')
                if ASK_TOOL in available:
                    self.assertFalse(available & {LIST, ORDER, STATUS, RESERVE})
                    if ASK_TOOL not in results:
                        return call_tools(
                            tool_call(ASK_TOOL, to=production.role.name, brief="核对 WO-2401 进度"),
                            tool_call(ASK_TOOL, to=material.role.name, brief="为 WO-2401 预留 10 块 PLATE-08",
                                      target={**PLATE, "quantity": 10, "unit": "块"}),
                        )
                    letters = [letter_text(b) for m in messages for b in m.content if isinstance(b, HintBlock) and b.source]
                    return text_response("\n".join(letters) or "等待回信")
                if ORDER in available:
                    if ORDER not in results:
                        return call_tools(tool_call(ORDER, work_order_id=ORDER_ID))
                    return text_response(_result_text(results[ORDER]))
                if STATUS not in results:
                    return call_tools(tool_call(STATUS, work_order_id=ORDER_ID))
                if RESERVE not in results:
                    return call_tools(tool_call(RESERVE, **PLATE, quantity=10))
                return text_response("预留结果 " + _result_text(results[RESERVE]))

            with TemporaryDirectory() as temp, closing(TestStorage(Path(temp) / "tasks.db")) as store:
                service = create_team_service(store, ScriptedModel(respond), members=members,
                                              approval_preview=approval_preview)
                service.start()
                try:
                    for approved in (False, True):
                        session = f"approval-{approved}"
                        await service.ask(session, "查询 WO-2401 并预留 10 块 PLATE-08")
                        async with asyncio.timeout(12):
                            while (view := service.get_session(session)).busy and not view.pending:
                                await asyncio.sleep(0.02)
                        self.assertIsNotNone(view.pending, view.jobs)
                        for value in ("WO-2401", "PLATE-08", "10"):
                            self.assertIn(value, view.pending.plans[0])
                        self.assertEqual((await steel(status))["reserved"], 0)
                        receipt = await service.decide(session, Decision(reply_id=view.pending.reply_id, approved=approved))
                        self.assertEqual(store.get_job(receipt.job_id).payload["target"],
                                         {**PLATE, "quantity": 10, "unit": "块"})
                        self.assertEqual(store.get_job(receipt.job_id).actor_session_key, member_key(session, material.role.name))
                        async with asyncio.timeout(12):
                            while (view := service.get_session(session)).busy:
                                await asyncio.sleep(0.02)
                        self.assertEqual(view.jobs[0].status, "succeeded", view.jobs)
                        self.assertIn("completed_steps", view.messages[-1].text)
                        self.assertIn("预留结果", view.messages[-1].text)
                        self.assertIn("用户已同意本次调用" if approved else "用户已拒绝本次调用", view.messages[-1].text)
                        line = await steel(status)
                        self.assertEqual((line["reserved"], line["available"]), (10, 18) if approved else (0, 28))
                finally:
                    await service.shutdown()


class ShipyardAssistanceTests(IsolatedAsyncioTestCase):
    async def test_production_reads_material_shortage_without_reservation(self):
        order = "WO-2401"
        material = "PLATE-08"
        refused = []
        observations = []

        def respond(messages, tools):
            names = {tool["function"]["name"] for tool in tools}
            results = {b.name: b for m in messages for b in m.get_content_blocks("tool_result")}
            if ASK_TOOL in names:
                letters = [letter_text(b) for m in messages for b in m.content
                           if isinstance(b, HintBlock) and b.source == "生产调度员"]
                if letters:
                    return text_response(letters[-1])
                return call_tools(tool_call(ASK_TOOL, to="生产调度员", brief=f"核查 {order} 的开工条件"))
            if ORDER in names:
                self.assertIn(ASSIST_TOOL, names)
                self.assertFalse({STATUS, RESERVE} & names)
                if ORDER not in results:
                    return call_tools(tool_call(ORDER, work_order_id=order))
                if ASSIST_TOOL not in results:
                    return call_tools(tool_call(ASSIST_TOOL, agent="material", objective=f"查 {order} 的 {material} 缺口"))
                answer = json.loads(_result_text(results[ASSIST_TOOL]))
                self.assertEqual(answer["status"], "completed", answer)
                return text_response(answer["content"])

            self.assertEqual(names, {STATUS, ASK_REQUESTER_TOOL})
            system = "\n".join(msg.get_text_content() for msg in messages if msg.role == "system")
            self.assertIn(STATUS, system)
            self.assertNotIn(RESERVE, system)
            # 模型即使凭空构造了写调用，临时专家也没有这项能力。
            if RESERVE not in results:
                return call_tools(tool_call(RESERVE, work_order_id=order, material_code=material, quantity=10))
            if STATUS not in results:
                refused.append(results[RESERVE].state)
                return call_tools(tool_call(STATUS, work_order_id=order))
            data = json.loads(_result_text(results[STATUS]))
            line = next(item for item in data["materials"] if item["material_code"] == material)
            observations.append((line["reserved"], line["available"], line["shortage"]))
            return text_response(f"{data['work_order_id']} {line['material_code']} 缺口 {line['shortage']} 块")

        with TemporaryDirectory() as tmp, closing(TestStorage(Path(tmp) / "shipyard")) as store:
            async with shipyard.open(store, ScriptedModel(respond)) as team, asyncio.timeout(30):
                request = await team.sessions.submit("shipyard", "检查开工条件", mode="react")
                while (view := team.sessions.get("shipyard")).busy:
                    self.assertIsNone(view.pending)
                    self.assertIsNone(view.clarification)
                    await asyncio.sleep(.02)
                self.assertEqual(view.jobs[0].status, "succeeded", view.jobs[0].last_error)
                children = store.children(store.get_job(request.root_job_id))
                helper, = [child for child in children if child.is_assistance]
                self.assertEqual(helper.member_name, "物料管理员")
                self.assertEqual(helper.payload["requester_role_id"], "production")
                self.assertEqual([child.member_name for child in children if child.is_member and child.kind == "inbox"],
                                 ["生产调度员"])
                self.assertFalse(any(store.interactions.for_job(child.job_id) for child in children))
                self.assertEqual(len(refused), 1)
                self.assertIn(refused[0], (ToolResultState.ERROR, ToolResultState.DENIED))
                self.assertEqual(observations, [(0, 28, 8)])
                self.assertIn("WO-2401 PLATE-08 缺口 8 块", view.messages[-1].text)
