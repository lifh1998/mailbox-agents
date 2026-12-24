"""只在任务开始时选择 ReAct 或 Plan。"""

from typing import TYPE_CHECKING, Literal

from agentscope.message import SystemMsg, UserMsg
from agentscope.model import ChatModelBase
from pydantic import BaseModel

from core.contracts.jobs import Job
from core.contracts.work import run_storage
from core.features.context.memory import inject_background
from core.features.context.projection import Dialogue
from core.sdk.model_calls import decide

from .ports import OrchestrationStore

if TYPE_CHECKING:
    from core.features.memory.service import MemorySession


class ModeChoice(BaseModel):
    mode: Literal["react", "plan"]


async def choose_mode(
    job: Job, store: OrchestrationStore, model: ChatModelBase, roster: str, memory: "MemorySession | None" = None,
) -> None:
    """只为尚未确定模式的入口任务选择一次，恢复使用数据库中的决定。"""
    guide = ""
    if memory and memory.config.enable_tools:
        guide = "长期记忆仅作背景。用户要求保存、修改或删除记忆时必须选 react。"
    context = [
        SystemMsg("system", "只为最后一条用户请求选择模式。简单对话、单次查询、无需专家或团队无法提供的能力用 react。"
                  "需要名册中的专家多方核对、有前后依赖或多阶段执行用 plan。选择 plan 即进入专家分工。"
                  + guide + "\n" + roster),
    ]
    history = await run_storage(store, lambda: Dialogue.read(store, job, store.load(job.conversation_id)).messages())
    context.extend(history)
    context.append(UserMsg("user", job.payload["text"]))
    context = await inject_background(memory, job.payload["text"], model, context)
    choice = await decide(model, context, ModeChoice, stage="模式选择", store=store, job=job)
    await run_storage(store, store.choose_mode, job, choice.mode)
