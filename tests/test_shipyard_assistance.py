"""真实船厂 MCP、AgentScope 和 PostgreSQL 下的生产侧只读补查。"""

import asyncio
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from agentscope.message import HintBlock, ToolResultState

from core.agents.mailbox import ASK_TOOL, REPORT_TOOL, letter_text
from core.domain.assistance import ASSIST_TOOL
from shipyard.team import ORDER, RESERVE, STATUS, shipyard
from tests.model_fixtures import ScriptedModel, _result_text, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage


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
                return call_tools(tool_call(REPORT_TOOL, content=answer["content"]))

            self.assertEqual(names, {STATUS})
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
