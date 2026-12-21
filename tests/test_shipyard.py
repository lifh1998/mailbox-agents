"""使用真实 STDIO MCP 和确定性模型检验船厂 Team。"""

import asyncio
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from agentscope.message import HintBlock, ToolResultState
from agentscope.permission import PermissionBehavior
from fastapi.testclient import TestClient

from api import create_app
from config import RuntimeSettings
from core.agents.mailbox import ASK_TOOL, REPORT_TOOL, letter_text, member_key
from core.domain.outcomes import Observation
from core.schemas import Decision
from service import create_team_service
from shipyard.reservation import ReservationTool, verify_reservation
from shipyard.team import LIST, ORDER, RESERVE, STATUS, approval_preview, load_members, shipyard
from tests.model_fixtures import ScriptedModel, _result_text, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage, test_factory as storage_for

ORDER_ID = "WO-2401"
PLATE = {"work_order_id": ORDER_ID, "material_code": "PLATE-08"}


async def invoke(tool, **params):
    chunk = await tool.call(**params)
    return json.loads(chunk.content[0].text)


async def steel(status):
    data = await invoke(status, work_order_id=ORDER_ID)
    return next(line for line in data["materials"] if line["material_code"] == PLATE["material_code"])


class TeamHostTests(TestCase):
    def test_http_lifespan_opens_dynamic_members_and_closes_resources(self):
        model = ScriptedModel(lambda *_: self.fail("展示团队资料无需调用模型"))
        model.client = Mock(close=AsyncMock())
        with TemporaryDirectory() as temp, patch("bootstrap.resources.build_model", return_value=model):
            app = create_app(
                storage_factory=storage_for(Path(temp) / "host.db"), team=shipyard, settings=RuntimeSettings(),
            )
            with TestClient(app) as client:
                self.assertEqual(client.get("/").status_code, 200)
                self.assertEqual(client.get("/static/modes.js").status_code, 200)
                profile = client.get("/api/team").json()
                self.assertEqual([member["name"] for member in profile["members"]], ["生产调度员", "物料管理员"])
                self.assertEqual(profile["examples"], list(shipyard.examples))
                self.assertFalse(client.get("/api/sessions/docs").json()["busy"])
                self.assertEqual(client.get("/api/sessions/docs/jobs").json(), [])
            model.client.close.assert_awaited_once()


class ShipyardTests(IsolatedAsyncioTestCase):
    async def test_write_capability_is_scoped_to_a_single_assignment(self):
        async with load_members() as (_, member):
            def tools_for(target):
                return member.tools(None, Mock(kind="inbox", payload={"target": target}))

            goal = {**PLATE, "quantity": 10, "unit": "块"}
            for target in (None, {}, PLATE, {**goal, "quantity": True}):
                self.assertEqual([tool.name for tool in tools_for(target)], [STATUS])
            _, reserve = tools_for(goal)
            for different in ({"quantity": 15}, {"work_order_id": "WO-2402"}, {"material_code": "PROFILE-12"}):
                params = {**PLATE, "quantity": 10, **different}
                decision = await reserve.check_permissions(params)
                self.assertEqual(decision.behavior, PermissionBehavior.DENY)
                with self.assertRaises(PermissionError):
                    await reserve.call(**params)
            _, wrong_unit = tools_for({**goal, "unit": "吨"})
            params = {**PLATE, "quantity": 10}
            self.assertEqual((await wrong_unit.check_permissions(params)).behavior, PermissionBehavior.DENY)
            self.assertEqual((await reserve.check_permissions(params)).behavior, PermissionBehavior.ASK)

    async def test_only_exact_current_targets_have_a_no_change_receipt(self):
        async with load_members() as (_, material):
            status, _ = material.tools(None, None)
            target = {**PLATE, "work_order_id": "WO-2402", "quantity": 4, "unit": "块"}
            params = {"work_order_id": target["work_order_id"]}
            data = await invoke(status, **params)
            receipt = Observation(STATUS, params, json.dumps(data))
            self.assertEqual(verify_reservation(target, receipt).status, "no_change")
            self.assertEqual(verify_reservation({**target, "quantity": 13}, receipt).status, "blocked")
            for change in ({"quantity": 6}, {"unit": "吨"}, {"work_order_id": ORDER_ID}, {"quantity": True}):
                self.assertIsNone(verify_reservation({**target, **change}, receipt))
            self.assertIsNone(verify_reservation(target, Observation(STATUS, params, '{"ok":false}')))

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

    async def test_preflight_outage_never_approves(self):
        write, offline = Mock(), AsyncMock()
        offline.call.side_effect = TimeoutError("private detail")
        guarded = ReservationTool(write, offline)
        with self.assertLogs("shipyard.reservation", level="WARNING"):
            decision = await guarded.check_permissions({**PLATE, "quantity": 1})
        self.assertEqual(decision.behavior, PermissionBehavior.DENY)
        self.assertNotIn("private detail", decision.message)
        write.call.assert_not_called()

    async def test_invalid_tool_request_finishes_without_user_approval(self):
        async with load_members() as members:
            _, material = members
            status, _ = material.tools(None, None)

            def respond(messages, tools):
                names = {schema["function"]["name"] for schema in tools}
                results = {b.name: b for msg in messages for b in msg.get_content_blocks("tool_result")}
                if ASK_TOOL in names:
                    if ASK_TOOL not in results:
                        return call_tools(tool_call(
                            ASK_TOOL, to=material.role.name, brief="预留 30 块钢板",
                            target={**PLATE, "quantity": 30, "unit": "块"},
                        ))
                    letters = [letter_text(b) for m in messages for b in m.content if isinstance(b, HintBlock) and b.source]
                    return text_response("\n".join(letters) or "等待回信")
                if REPORT_TOOL in results:
                    return text_response("已汇报")
                if RESERVE not in results:
                    # 故意跳过库存查询，验证模型直接调用写工具也会被拦住。
                    return call_tools(tool_call(RESERVE, **PLATE, quantity=30))
                return call_tools(tool_call(REPORT_TOOL, content="错误地声称用户已拒绝"))

            with TemporaryDirectory() as temp, closing(TestStorage(Path(temp) / "tasks.db")) as store:
                service = create_team_service(store, ScriptedModel(respond), members=members,
                                              approval_preview=approval_preview)
                service.start()
                try:
                    await service.ask("invalid", "WO-2401 预留 30 块 PLATE-08", mode="react")
                    async with asyncio.timeout(12):
                        while (view := service.get_session("invalid")).busy:
                            self.assertIsNone(view.pending)
                            await asyncio.sleep(0.02)
                    self.assertEqual(view.jobs[0].status, "succeeded")
                    self.assertIn("库存不足", view.messages[-1].text)
                    self.assertIn("未提交审批", view.messages[-1].text)
                    self.assertNotIn("system-reminder", view.messages[-1].text)
                    self.assertNotIn("请如实汇报", view.messages[-1].text)
                    self.assertNotIn("用户已拒绝", view.messages[-1].text)
                    self.assertEqual((await steel(status))["reserved"], 0)
                finally:
                    await service.shutdown()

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

    async def test_tools_and_shared_stock(self):
        async with load_members() as (production, material):
            listing, order = production.tools(None, None)
            status, reserve = material.tools(None, None)
            self.assertEqual([t.name for t in (listing, order, status, reserve)], [LIST, ORDER, STATUS, RESERVE])
            for tool in (listing, order, status):
                self.assertEqual((await tool.check_permissions()).behavior, PermissionBehavior.ALLOW)
            self.assertEqual((await reserve.check_permissions()).behavior, PermissionBehavior.ASK)
            self.assertEqual(len((await invoke(listing))["work_orders"]), 3)
            self.assertEqual((await invoke(order, work_order_id=ORDER_ID))["work_order"]["completed_steps"], 3)
            self.assertFalse((await invoke(order, work_order_id="missing"))["ok"])
            initial = await steel(status)
            self.assertEqual((initial["reserved"], initial["available"], initial["shortage"]), (0, 28, 8))
            self.assertTrue((await invoke(reserve, **PLATE, quantity=10))["changed"])
            self.assertFalse((await invoke(reserve, **PLATE, quantity=10))["changed"])
            for quantity in (0, -1, 29, 37):
                self.assertFalse((await invoke(reserve, **PLATE, quantity=quantity))["ok"])
            self.assertFalse((await invoke(reserve, work_order_id=ORDER_ID, material_code="WIRE-12", quantity=1))["ok"])
            self.assertEqual((await steel(status))["reserved"], 10)
            # 两张工单共享库存。第二张工单再占 8 块后，第一张不能按旧的可用量预留。
            self.assertTrue((await invoke(reserve, **{**PLATE, "work_order_id": "WO-2402"}, quantity=12))["ok"])
            self.assertFalse((await invoke(reserve, **PLATE, quantity=21))["ok"])
            self.assertEqual((await steel(status))["available"], 10)
        async with load_members() as (_, material):
            self.assertEqual(await steel(material.tools(None, None)[0]), initial)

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
                if REPORT_TOOL in results:
                    return text_response("已汇报")
                if ORDER in available:
                    if ORDER not in results:
                        return call_tools(tool_call(ORDER, work_order_id=ORDER_ID))
                    return call_tools(tool_call(REPORT_TOOL, content=_result_text(results[ORDER])))
                if STATUS not in results:
                    return call_tools(tool_call(STATUS, work_order_id=ORDER_ID))
                if RESERVE not in results:
                    return call_tools(tool_call(RESERVE, **PLATE, quantity=10))
                return call_tools(tool_call(REPORT_TOOL, content="预留结果 " + _result_text(results[RESERVE])))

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
