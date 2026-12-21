"""会话投影保留原文和根任务标识，单独给出本段可交付的正文。"""

from unittest import TestCase

from agentscope.message import (
    AssistantMsg, HintBlock, TextBlock, ToolCallBlock, ToolResultBlock, ToolResultState, UserMsg,
)
from agentscope.state import AgentState

from core.agents.snapshots import AgentSnapshot
from core.agents.state import ROOT_METADATA
from core.agents.tools.ask_user import AskUser


class MessageProjectionTests(TestCase):
    def test_only_text_after_last_tool_is_an_answer_candidate(self):
        reply = AssistantMsg("Leader", [
            TextBlock(text="开始查询"),
            ToolCallBlock(id="call", name="lookup", input="{}"),
            TextBlock(text="处理中"),
            ToolResultBlock(id="call", name="lookup", output="原始数据", state=ToolResultState.SUCCESS),
            TextBlock(text="第一段"),
            TextBlock(text="第二段"),
        ], metadata={ROOT_METADATA: "root"})
        item, = AgentSnapshot(AgentState(context=[reply])).messages(set())
        self.assertEqual(item.text, "开始查询\n处理中\n第一段\n第二段")
        self.assertEqual(item.answer_text, "第一段\n第二段")
        self.assertEqual(item.root_job_id, "root")

    def test_clarifications_and_report_keep_one_root(self):
        meta = {ROOT_METADATA: "r1"}
        letter = HintBlock(source="专家", hint="核验通过")
        state = AgentState(context=[
            UserMsg("user", "核验", metadata=meta),
            AssistantMsg("Leader", [
                ToolResultBlock(id="q", name=AskUser.name, state=ToolResultState.SUCCESS,
                                metadata={"question": "哪一项？"}, output="第一项"),
                TextBlock(text="已委派"), letter, TextBlock(text="核验完成"),
            ], metadata=meta),
            UserMsg("user", "核验", metadata={ROOT_METADATA: "r2"}),
            AssistantMsg("Leader", [TextBlock(text="准备查询"), ToolCallBlock(id="c2", name="lookup", input="{}")],
                         metadata={ROOT_METADATA: "r2"}),
            AssistantMsg("Leader", "旧记录"),
        ])
        messages = AgentSnapshot(state).messages({letter.id})
        self.assertEqual([m.root_job_id for m in messages], ["r1"] * 6 + ["r2", "r2", None])
        self.assertEqual([m.text for m in messages[1:6]], ["哪一项？", "第一项", "已委派", "核验通过", "核验完成"])
        self.assertEqual([m.answer_text for m in messages], [None] * 5 + ["核验完成", None, None, "旧记录"])
        self.assertEqual(messages[4].letter_id, letter.id)
