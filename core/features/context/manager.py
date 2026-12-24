"""在信箱划定的可见范围内构造模型输入。一个实例只服务于一个已领取的执行项。"""

from datetime import datetime, timezone
from typing import TYPE_CHECKING

from agentscope.agent import Agent
from agentscope.message import SystemMsg
from agentscope.middleware import MiddlewareBase
from agentscope.state import AgentState

from core.contracts.jobs import Job
from core.contracts.tools import MEMORY_TOOLS
from core.contracts.work import run_storage
from core.features.assistance.models import ASSIST_TOOL
from core.features.interaction.ask_user import AskUser
from core.features.mailbox.ports import MailboxStore
from core.sdk.messages import letter_text
from core.sdk.model_calls import ModelCallError

from .budget import ContextBudget, Material, materials
from .compression import ContextCompressor
from .memory import inject_background
from .projection import Dialogue, WorkSummary
from .tools import COMPRESS_TOOL

if TYPE_CHECKING:
    from core.features.memory.service import MemorySession


class ContextManager(MiddlewareBase):
    def __init__(
        self, store: MailboxStore, job: Job, state: AgentState, protected: frozenset[str],
        memory: "MemorySession | None" = None,
    ):
        self.store = store
        self.job = job
        self.state = state
        self.protected = protected | MEMORY_TOOLS | {AskUser.name, COMPRESS_TOOL, ASSIST_TOOL}
        self.memory = memory
        self._manual = False
        self._items: list[Material] = []
        self._dialogue = Dialogue.read(store, job, state)

    async def on_compress_context(self, agent, input_kwargs, next_handler):
        # SDK 此时尚未执行信箱隔离，原地压缩还会移除交付核验需要的工具回执。
        # 将检查延后到 on_model_call，覆盖新来信、审批恢复和普通推理三条路径。
        return

    async def on_system_prompt(self, agent, current_prompt):
        # SDK 的运行时提示按完整存档计数。团队改用本次推理可见的输入计算预算。
        return current_prompt + "\n当前时间 " + datetime.now(timezone.utc).isoformat(timespec="minutes")

    async def compress_context(self) -> str:
        if self.job.is_member:
            raise ValueError("只有 Leader 可以主动压缩上下文。")
        if self._manual:
            return "本轮已经检查过压缩，请继续处理当前请求。"
        self._manual = True
        changed = await self._compress(manual=True)
        return "上下文已压缩，原记录已保留。" if changed else "未更新摘要，保留原有上下文。"

    async def _compress(self, *, manual: bool) -> bool:
        changed = await self._compressor.dialogue(self._dialogue, keep=1)
        items = await self._budget.older(self._items, manual=manual)
        if items:
            stage = "分工摘要" if self.job.is_member else "任务摘要"
            text = await self._compressor.summarize(stage, self._work.text, [item.record for item in items])
            if text:
                self._work.commit(self.state, text, {item.key for item in items})
                self._work = WorkSummary.read(self.state, self._work.scope)
                changed = True
        return changed

    async def on_model_call(self, agent: Agent, input_kwargs: dict, next_handler):
        model = input_kwargs["current_model"]
        self._budget = ContextBudget(model, agent.context_config)
        self._compressor = ContextCompressor(self.store, self.job, model)
        system, *current = input_kwargs["messages"]
        letters = await run_storage(self.store, self.store.received_mail, self.job)
        # 分工信 ID 在重试、重启和审批恢复时保持不变。新分工即使属于同一根任务也有新 ID。
        scope = self.job.root_job_id
        if self.job.is_member:
            scope += "/" + (letters[0].id if letters else self.job.job_id)
        self._work = WorkSummary.read(self.state, scope)

        # 专家必须始终看到分工原文。Leader 可以压缩本任务的旧回信。
        mail_ids = set() if self.job.is_member else {letter.id for letter in letters}

        def project():
            work = self._work.project(current)
            self._items = materials(work, mail_ids, self.protected)
            return [system, *self._dialogue.messages(), *work]

        tools = input_kwargs["tools"]
        messages = project()
        usage = await self._budget.usage(messages, tools)
        if usage >= agent.context_config.trigger_ratio:
            if await self._compress(manual=False):
                messages = project()
                usage = await self._budget.usage(messages, tools)
            # 最近的一组问答自身也可能很长。没有空间时才归纳这组原文。
            if usage >= agent.context_config.trigger_ratio and len(self._dialogue.turns) == 1:
                if await self._compressor.dialogue(self._dialogue, keep=0):
                    messages = project()
                    usage = await self._budget.usage(messages, tools)
        if usage >= 1:
            raise ModelCallError("当前请求和保留资料超出模型上下文窗口，已保留原始记录。请缩小本次请求范围。")
        if self._manual:
            tools = [tool for tool in tools if tool["function"]["name"] != COMPRESS_TOOL]
            messages[0] = SystemMsg("system", system.get_text_content() + "\n本轮已处理压缩请求，继续原任务。")
        elif (usage >= agent.context_config.trigger_ratio - agent.context_config.context_buffer_ratio
              and any(tool["function"]["name"] == COMPRESS_TOOL for tool in tools)):
            messages[0] = SystemMsg("system", system.get_text_content() +
                                    f"\n当前上下文约占窗口的 {usage:.0%}，阶段结束时可调用 {COMPRESS_TOOL}。")
        if self.memory and self.memory.config.auto_recall and usage < agent.context_config.trigger_ratio:
            if self.job.is_member:
                # 专家检索只依据本分工，不向它透传原用户问题或其他专家的来信。
                query = letter_text(letters[0]) if letters else ""
            else:
                root = await run_storage(self.store, self.store.get_job, self.job.root_job_id)
                query = root.payload.get("text", "")
            messages = await inject_background(
                self.memory, query, model, messages, tools, trigger_ratio=agent.context_config.trigger_ratio,
            )
        return await next_handler(**{**input_kwargs, "messages": messages, "tools": tools})
