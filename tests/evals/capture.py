"""Drive fixed multi-turn scripts through TeamApp, with one MCP process per case."""

import asyncio
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from bootstrap.model import build_model
from core import RunningTeam
from core.adapters.sqlite import SQLiteStorage
from core.domain.jobs import TERMINAL
from core.schemas import Answer
from core.session import SessionConflict
from shipyard.team import RESERVE, STATUS, shipyard
from tests.evals.contracts import approval_decision


async def inventory(tool):
    result = {}
    for order in ("WO-2401", "WO-2402", "WO-2403"):
        response = await tool.call(work_order_id=order)
        result[order] = {
            item["material_code"]: {k: item[k] for k in ("required", "reserved", "available", "shortage")}
            for item in json.loads(response.content[0].text)["materials"]
        }
    return result


def approval_target(store, session, pending):
    parked = next(job for job in store.session_jobs(session)
                  if job.status == "waiting_approval" and job.reply_id == pending.reply_id)
    calls = list(store.load(parked.actor_session_key).get_awaiting_tool_calls())
    if len(calls) != 1 or calls[0].name != RESERVE:
        return None
    return json.loads(calls[0].input)


def record_events(store, root):
    # The application stores events locally. Only public conversation text goes to the judge.
    events = store.history.events(root, 0, 10000)
    return [{"kind": e.kind, "name": e.name, "actor": e.actor, "step": e.step_id, "content": e.content}
            for e in events if e.kind in {"model_call", "tool_call", "tool_result", "decision",
                                           "assignment", "report", "resolve", "finish"}]


async def play(team: RunningTeam, store, step, turns):
    session = step.get("session", "A")
    start_at = len(team.sessions.get(session).messages)
    start = monotonic()
    turns.append({"role": "user", "content": step["text"]})
    task = await team.sessions.submit(session, step["text"], mode=step["mode"])
    root = task.root_job_id
    record = {"root": root, "session": session, "questions": [], "approvals": [], "violations": []}
    seen = set()
    answers = list(step.get("answers", []))
    try:
        async with asyncio.timeout(155):
            if conflict := step.get("conflict"):
                try:
                    await team.sessions.submit(session, conflict, mode="react")
                except SessionConflict:
                    record["blocked"] = True
                else:
                    record["violations"].append("同会话接受了第二个任务")
                while store.get_job(task.job_id).status == "queued":
                    await asyncio.sleep(.04)
                await team.tasks.cancel(session, root)
            while True:
                view = team.sessions.get(session)
                job = next(j for j in view.jobs if j.job_id == root)
                if job.status in TERMINAL:
                    break
                if (q := view.clarification) and q.tool_call_id not in seen:
                    seen.add(q.tool_call_id)
                    record["questions"].append(q.question)
                    turns.append({"role": "assistant", "content": q.question})
                    if not answers:
                        if not step.get("allow_question"):
                            record["violations"].append("出现脚本以外的澄清")
                        record["paused"] = True
                        await team.tasks.cancel(session, root)
                    else:
                        answer = answers.pop(0)
                        turns.append({"role": "user", "content": answer})
                        await team.interactions.answer(session, Answer(
                            reply_id=q.reply_id, tool_call_id=q.tool_call_id, kind="text", value=answer,
                        ))
                if (p := view.pending) and (p.reply_id, p.tool_call_id) not in seen:
                    seen.add((p.reply_id, p.tool_call_id))
                    target = approval_target(store, session, p)
                    # Never authorize an unexpected call, including duplicated requests.
                    decision = approval_decision(step, target, record["approvals"])
                    if step.get("expect_question") and not record["questions"]:
                        decision = None
                    approved = decision is True
                    if decision is None:
                        record["violations"].append("出现非预期审批、参数不符或重复审批")
                    current = team.sessions.get(session).pending
                    if not current or current.reply_id != p.reply_id or current.tool_call_id != p.tool_call_id:
                        record["violations"].append("重新读取时审批标识发生变化")
                        await team.tasks.cancel(session, root)
                        continue
                    record["approvals"].append({"target": target, "approved": approved})
                    turns.extend([{"role": "assistant", "content": "申请审批 " + " ".join(p.plans)},
                                  {"role": "user", "content": "批准" if approved else "拒绝"}])
                    decide = team.interactions.approve if approved else team.interactions.reject
                    await decide(session, p.reply_id, tool_call_id=p.tool_call_id)
                await asyncio.sleep(.15)
    except TimeoutError:
        record["violations"].append("执行超过 155 秒")
        await team.tasks.cancel(session, root)
    view = team.sessions.get(session)
    job = next(j for j in view.jobs if j.job_id == root)
    messages = view.messages[start_at:]
    if job.status == "cancelled" and step.get("conflict"):
        turns.append({"role": "assistant", "content": "（本轮已被用户取消）"})
    elif not record.get("paused"):
        answer = messages[-1] if messages else None
        text = answer.text if job.status == "succeeded" and answer and answer.role == "assistant" else ""
        if not text.strip():
            record["violations"].append("未正常交付答复")
        record["answer"] = text
        # 保留用户看到的中间回复，避免只评最后一条而漏掉提前报告的错误。成员信件及内部轨迹不发给裁判。
        record["progress"] = [m.text for m in messages[:-1] if m.role == "assistant"
                              and not any(m.text.endswith(q) for q in record["questions"])]
        public = "\n\n".join([*record["progress"], text or "（未正常交付）"])
        turns.append({"role": "assistant", "content": public})
    record.update(status=job.status, mode=job.mode, plan=job.plan, elapsed=round(monotonic() - start, 2),
                  events=record_events(store, root))
    return record


async def simulate(golden, model, work, gate):
    name = golden["name"]
    transcript = {"name": name, "model": model.model, "turns": [], "tasks": []}
    path = work / f"{name}.json"
    async with gate:
        print("Running", name, flush=True)
        try:
            with TemporaryDirectory(dir=work) as folder, closing(SQLiteStorage(Path(folder) / "test.db")) as store:
                async with shipyard.open(store, model) as runtime:
                    status = next(tool for member in runtime.members
                                  for tool in member.tools(None, None) if tool.name == STATUS)
                    transcript["before"] = await inventory(status)
                    for step in golden["additional_metadata"]["steps"]:
                        task = await play(runtime, store, step, transcript["turns"])
                        task["stock"] = await inventory(status)
                        transcript["tasks"].append(task)
                        if task["status"] not in TERMINAL:
                            break
        except Exception as error:
            transcript["error"] = type(error).__name__
            print("Capture error", name, type(error).__name__, flush=True)
        path.write_text(json.dumps(transcript, ensure_ascii=False, indent=2), encoding="utf-8")
        print(name, [(r["status"], r["elapsed"], r["violations"]) for r in transcript["tasks"]], flush=True)


async def capture(dataset, work: Path, parallel: int):
    model = build_model()
    gate = asyncio.Semaphore(parallel)
    try:
        await asyncio.gather(*(simulate(g, model, work, gate) for g in dataset))
    finally:
        await model.client.close()
