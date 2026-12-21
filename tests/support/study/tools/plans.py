"""学习计划读写工具，演示 AgentScope 的工具权限机制。

同一个 Toolkit 里两种权限策略：读操作直接放行，写操作触发人工审批。
"""

import json

from agentscope.message import ToolCallBlock
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.state import AgentState
from agentscope.tool import FunctionTool

from core.domain.jobs import Job

from .plan_store import StudyStore

SAVE_TOOL = "save_study_plan"
RECALL_TOOL = "recall_study_plan"


def plan_approval_preview(calls: list[ToolCallBlock]) -> list[str]:
    previews = []
    for call in calls:
        if call.name == SAVE_TOOL:
            try:
                plan = json.loads(call.input).get("plan")
            except (ValueError, AttributeError):
                plan = None
            if isinstance(plan, str):
                previews.append(plan)
                continue
        previews.append(f"{call.name} {call.input}")
    return previews


def plan_tools(store: StudyStore, session_id: str, job: Job | None = None) -> list[FunctionTool]:
    """为当前会话构建计划工具。用闭包绑定 store 和 session_id，
    工具函数签名里就只剩 LLM 需要填的业务参数。"""

    def save_study_plan(plan: str, _agent_state: AgentState) -> str:
        """提交完整计划并弹出同意、拒绝按钮，用户同意后系统才会保存。请直接调用，无需先口头询问。"""
        # _agent_state 由框架注入（is_state_injected=True），LLM 看不到也填不了；
        # reply_id 参与唯一约束，同一轮重复批准不会写入重复计划。
        store.save_plan(session_id, _agent_state.reply_id, plan, job)
        return "已批准，学习计划已写入 PostgreSQL。"

    def recall_study_plan() -> str:
        """Read the latest approved plan for the current session."""
        return store.latest_plan(session_id) or "这个会话还没有已批准的学习计划。"

    return [
        FunctionTool(
            save_study_plan,
            name=SAVE_TOOL,
            is_state_injected=True,
            # ASK：Agent 调用到此工具时框架暂停并发出 RequireUserConfirmEvent，
            # 等用户批准后才真正执行函数体——这是整个审批断点机制的源头。
            permission=PermissionDecision(behavior=PermissionBehavior.ASK, message="写入计划需要用户批准"),
        ),
        FunctionTool(
            recall_study_plan,
            name=RECALL_TOOL,
            is_read_only=True,
            permission=PermissionDecision(behavior=PermissionBehavior.ALLOW, message="只读查询"),
        ),
    ]
