"""领取后的入口，统一管理取消、错误收尾、释放执行权与最终快照。"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from agentscope.state import AgentState

from core.contracts.bus import ConversationBus
from core.contracts.jobs import Job, JobStopped
from core.contracts.work import run_storage
from core.features.assistance.models import AssistanceResult
from core.features.mailbox.turn import DeliveryError
from core.features.orchestration.models import PlanError
from core.sdk.model_calls import ModelCallError
from core.sdk.state import interrupt_pending

from .assistance import run_assistance
from .configuration import AgentConfiguration
from .dispatch import WakeDispatcher
from .events import TurnEvents
from .storage import Storage
from .turn import AgentTurn

logger = logging.getLogger(__name__)


class AgentRunner:
    def __init__(
        self,
        store: Storage,
        dispatcher: WakeDispatcher,
        get_bus: Callable[[str], ConversationBus],
        snapshot: Callable[[str], dict],
        configure: Callable[[Job], AgentConfiguration],
        prepare: Callable[[Job], Awaitable[None]] | None = None,
    ) -> None:
        self.store = store
        self.dispatcher = dispatcher
        self.get_bus = get_bus
        self.snapshot = snapshot
        self.configure = configure
        self.prepare = prepare

    async def run(self, job: Job) -> None:
        state = None
        bus = self.get_bus(job.conversation_id)
        config = None
        turn = None
        settled = False
        output = TurnEvents(job, self.store, bus, self.snapshot)

        logger.info("Agent job running session=%s job=%s attempt=%s", job.conversation_id, job.job_id, job.attempts)
        try:
            if self.prepare and not job.resuming and not job.is_assistance:
                await self.prepare(job)
            state = (AgentState(session_id=job.actor_session_key) if job.is_assistance
                     else await run_storage(self.store, self.store.load, job.actor_session_key))
            config = self.configure(job)
            output.name = config.name
            await output.emit("turn_start", {
                "question": job.payload.get("text") if not job.input_bound and not job.resuming else None,
                "view": await run_storage(self.store, self.snapshot, job.conversation_id),
            })
            if job.is_assistance:
                result = await run_assistance(job, state, config, output)
                settled = await run_storage(self.store, self.store.finish_assistance, job, result, state=state)
                return
            turn = await run_storage(self.store, AgentTurn, job, state, config, self.store, output)
            settled = await turn.execute()
        except (asyncio.CancelledError, JobStopped) as exc:
            await run_storage(self.store, output.failed, type(exc).__name__)
            if not self.dispatcher.stopping:
                settled = await run_storage(self.store, self.store.finish_job, job, "cancelled")
        except Exception as exc:
            await run_storage(self.store, output.failed, type(exc).__name__)
            current = await run_storage(self.store, self.store.get_job, job.job_id)
            if current and current.cancel_requested:
                settled = await run_storage(self.store, self.store.finish_job, job, "cancelled")
            elif job.is_assistance and not self.dispatcher.stopping:
                logger.warning("Assistance failed job=%s type=%s", job.job_id, type(exc).__name__)
                result = AssistanceResult(status="failed", content="协助执行失败，请检查可用的只读工具。")
                settled = await run_storage(self.store, self.store.finish_assistance, job, result)
            elif not self.dispatcher.stopping:
                if turn and await run_storage(self.store, turn.decision_delivered):
                    settled = await run_storage(self.store, self.store.finish_job, job, "succeeded", state)
                    return
                detail = str(exc)
                if turn and turn.reply_error and not isinstance(exc, (DeliveryError, ModelCallError, PlanError)):
                    detail = turn.reply_error
                logger.error("Agent job failed session=%s job=%s attempt=%s type=%s detail=%s",
                             job.conversation_id, job.job_id, job.attempts, type(exc).__name__, detail)
                if state is None or (config and config.commit):
                    # 结算失败时只保留已绑定的输入，不能展示已回滚的分工。
                    state = await run_storage(self.store, self.store.load, job.actor_session_key)
                interrupt_pending(state)
                settled = await run_storage(self.store, self.store.finish_job, job, "failed", state, detail)
                if settled:
                    await output.emit("error", {"detail": detail})
        finally:
            self.dispatcher.finish(job)
            if settled and not self.dispatcher.stopping:
                if config and config.stream_answer:
                    await bus.flush_segment()
                await output.emit("done", await run_storage(self.store, self.snapshot, job.conversation_id))
