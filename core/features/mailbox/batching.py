"""Leader 的收信策略。读取已提交的执行项，不另存批次或计时器。"""

from collections.abc import Sequence
from dataclasses import dataclass
from time import time

from core.contracts.jobs import Job

# 限制普通回信聚合的等待时间，不取消仍在执行的专家。由下一次调度检查放行。
MAX_REPLY_WAIT_SECONDS = 30.0


@dataclass(frozen=True)
class ReplyBatch:
    """同一轮推理可以绑定的回信。等待期间保持原信未读。"""

    sequences: tuple[int, ...] = ()
    waiting: bool = False

    @classmethod
    def for_react(cls, leader: Job, family: Sequence[Job], *, now: float | None = None) -> "ReplyBatch":
        """调度领用和推理前检查共用此规则，避免活跃的 Leader 提前消费第一封回信。"""
        siblings = [item for item in family if item.root_job_id == leader.root_job_id]
        ready = []
        claimed = False
        for item in siblings:
            if (item.inbox_seq is None or item.actor_session_key != leader.actor_session_key
                    or item.input_bound or item.status not in {"queued", "running"}):
                continue
            # 已领取的信件仍须交付给执行者。其余每封信必须单独验证来源终态。
            if item.job_id == leader.job_id and item.status == "running":
                claimed = True
            elif not item.reply_ready(siblings):
                continue
            ready.append(item)

        if not ready:
            return cls()
        if not claimed and _wait_for_queries(siblings, ready, time() if now is None else now):
            return cls(waiting=True)
        return cls(tuple(item.inbox_seq for item in ready))


def _wait_for_queries(siblings: Sequence[Job], ready: Sequence[Job], now: float) -> bool:
    """只聚合普通独立查询。追问、异常、待审批和操作回执均需及时处理。"""
    sources = set()
    for reply in ready:
        data = reply.payload
        # 投递时刻随信件持久化，重启和接管不重新计时。旧信件没有时刻，直接放行。
        if now - data.get("reported_at", 0) >= MAX_REPLY_WAIT_SECONDS:
            return False
        report = data.get("report") or {}
        if (data.get("report_kind") not in {"result", "completed"} or data.get("resolution")
                or report.get("outcome") or report.get("outcomes")):
            return False
        sources.add(data.get("source_job_id"))

    pending = False
    for job in siblings:
        if not job.is_member or job.kind != "inbox":
            continue
        if job.status == "succeeded" and job.job_id not in sources:
            continue
        if job.status not in {"queued", "running", "waiting_assistance", "succeeded"} or job.cancel_requested:
            return False
        task = job.payload
        if (job.deciding or task.get("review_required") or task.get("target") is not None
                or task.get("targets")):
            return False
        if job.status != "succeeded":
            pending = True
    return pending
