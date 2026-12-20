"""执行事件的公开内容和 AgentScope 快照采集。"""

from abc import ABC, abstractmethod

from agentscope.message import TextBlock, ToolCallBlock, ToolResultBlock, ToolResultState
from agentscope.state import AgentState

from core.domain.disclosure import public_text, public_tool_input
from core.domain.jobs import Job
from core.domain.memory import MEMORY_TOOLS


class ExecutionHistory(ABC):
    def record(
        self, job: Job, kind: str, content: str, *, name: str | None = None, key: str | None = None,
        actor: str | None = None, step_id: str | None = None,
    ) -> None:
        """所有驱动使用相同的脱敏规则、专家名和事件幂等键。"""
        scope = f"{job.job_id}:{job.turn_id}" if job.resume_kind else job.job_id
        self._append(
            job, kind, public_text(content), actor=actor or job.member_name or "Leader",
            name=name, step_id=step_id or job.payload.get("step_id"),
            key=key or f"{scope}:{job.attempts}:{kind}",
        )

    @abstractmethod
    def _append(
        self, job: Job, kind: str, content: str, *,
        actor: str, name: str | None, step_id: str | None, key: str,
    ) -> None:
        """在调用方事务内按根任务与 key 去重写入。"""

    def capture(self, job: Job, state: AgentState) -> None:
        reply = state.get_reply_message()
        if not reply or reply.metadata.get("root_job_id") != job.root_job_id:
            return
        for block in reply.content:
            if not isinstance(block, (TextBlock, ToolCallBlock, ToolResultBlock)):
                continue
            key = f"{reply.id}:{block.type}:{block.id}"
            if isinstance(block, TextBlock) and block.text:
                self.record(job, "text", block.text, key=key)
            elif isinstance(block, ToolCallBlock):
                self.record(job, "tool_call", public_tool_input(block.name, block.input), name=block.name, key=key)
            elif isinstance(block, ToolResultBlock) and block.state != ToolResultState.RUNNING:
                if block.name in MEMORY_TOOLS:
                    self.record(job, "tool_result", str(block.state), name=block.name, key=key)
                    continue
                output = block.output
                if not isinstance(output, str):
                    output = "\n".join(b.text for b in output if isinstance(b, TextBlock))
                self.record(job, "tool_result", f"{block.state}\n{output}", name=block.name, key=key)
