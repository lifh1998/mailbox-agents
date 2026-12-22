import asyncio
import json
from contextlib import aclosing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

import psycopg
from agentscope.message import HintBlock, ToolCallBlock, ToolCallState, ToolResultBlock, UserMsg
from agentscope.state import AgentState
from agentscope.tool import FunctionTool
from fastapi.testclient import TestClient

from api import create_app
from config import RuntimeSettings
from core.agents.approval import describe_approval
from core.agents.mailbox import ASK_REQUESTER_TOOL, ASK_TOOL, letter_text, member_key
from core.agents.state import ROOT_METADATA, tag_reply
from core.domain.jobs import JobConflict, JobStopped
from core.runtime import REPLAY_WINDOW, InMemoryConversationBus
from core.schemas import Answer, Decision
from service import SessionConflict, SubscriptionService
from tests.model_fixtures import (
    EXERCISE_TOOL_NAME,
    PLAN_MEMBER,
    ScriptedModel,
    call_tools,
    delegate_plan,
    study_response,
    text_response,
    tool_call,
)
from tests.support.postgres import connect, test_factory as storage_for
from tests.support.study.team import STUDY_TEAM, create_study_service
from tests.support.study.team.agents import exercise_agent, plan_agent
from tests.support.study.tools import RECALL_TOOL, SAVE_TOOL
from tests.support.study.tools.plan_store import StudyStore


class JobStoreTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.db"
        self.store = StudyStore(self.path)
        self.addCleanup(lambda: self.store.close())

    def restart(self):
        self.store.close()
        self.store = StudyStore(self.path)
        self.store.recover_jobs(now=time() + 1000)

    def test_accepted_request_survives_restart(self):
        job = self.store.enqueue_message("chat", "original question", "client-id")
        self.restart()
        self.assertEqual(self.store.pending_jobs(), [job])
        self.assertEqual(self.store.enqueue_message("chat", "original question", "client-id"), job)

    def test_mail_ack_and_snapshot_commit_together(self):
        leader = self.store.enqueue_message("chat", "question", None)
        leader = self.store.claim_job(leader.job_id)
        self.store.send_mail(leader, "chat::member", "leader", "work", "assign:member")
        mail = next(job for job in self.store.pending_jobs() if job.kind == "inbox")
        worker = self.store.claim_job(mail.job_id)
        state = self.store.load(worker.actor_session_key)
        state.context.append(UserMsg(name="user", content="old context"))
        self.store.save(state)
        self.assertEqual(len(self.store.unread_mail(worker)), 1)
        write = self.store._write_state

        def fail_after_write(state_to_save):
            write(state_to_save)
            raise RuntimeError("simulated interruption before commit")

        state.context.append(UserMsg(name="user", content="uncommitted context"))
        with patch.object(self.store, "_write_state", fail_after_write), self.assertRaises(RuntimeError):
            self.store.bind_input(worker, state, [worker.inbox_seq])
        self.assertEqual(len(self.store.load(worker.actor_session_key).context), 1)
        self.assertEqual(len(self.store.unread_mail(worker)), 1)
        state.context.pop()
        self.store.bind_input(worker, state, [worker.inbox_seq])
        self.restart()
        worker = self.store.get_job(worker.job_id)
        self.assertTrue(worker.input_bound)
        self.assertEqual(self.store.unread_mail(worker), [])
        self.assertEqual(self.store.load(worker.actor_session_key).context[0].get_text_content(), "old context")

    def test_cancel_one_child_leaves_sibling_queued(self):
        leader = self.store.enqueue_message("chat", "question", None)
        leader = self.store.claim_job(leader.job_id)
        self.store.send_mail(leader, "chat::a", "leader", "work A", "assign:a")
        self.store.send_mail(leader, "chat::b", "leader", "work B", "assign:b")
        self.store.finish_job(leader, "succeeded")
        first, second = self.store.pending_jobs()
        self.store.cancel_job(first)
        self.restart()
        self.assertEqual(self.store.get_job(first.job_id).status, "cancelled")
        self.assertEqual(self.store.get_job(second.job_id).status, "queued")
        self.assertEqual(self.store.get_job(leader.root_job_id).status, "running")

    def test_unknown_effect_stays_interrupted_after_restart(self):
        job = self.store.enqueue_message("chat", "question", None)
        self.store.claim_job(job.job_id, retryable=False)
        self.restart()
        self.assertEqual(self.store.pending_jobs(), [])
        self.assertEqual(self.store.get_job(job.root_job_id).status, "interrupted")

    def test_old_member_report_restores_delivery_receipt(self):
        leader = self.store.enqueue_message("chat", "question", None)
        leader = self.store.claim_job(leader.job_id)
        self.store.send_mail(leader, "chat::member", "leader", "work", "assign:member")
        self.store.finish_job(leader, "succeeded")
        assignment, = self.store.pending_jobs()
        member = self.store.claim_job(assignment.job_id, retryable=False)
        key = f"report:{member.job_id}"
        self.store.send_mail(member, "chat", "member", "result", key)
        self.assertFalse(self.store.get_job(member.job_id).effect_committed)

        self.restart()
        restored = self.store.get_job(member.job_id)
        self.assertEqual(restored.status, "queued")
        self.assertTrue(restored.effect_committed)
        self.assertTrue(self.store.has_delivery(restored, key))

    def test_trace_upgrade_keeps_old_events_and_rejects_stale_attempts(self):
        queued = self.store.enqueue_message("chat", "before upgrade", "first")
        with connect(self.path) as db:
            db.execute("ALTER TABLE execution_events DROP COLUMN trace")
        self.restart()
        previous, = self.store.history.events(queued.root_job_id, 0, 100)
        self.assertEqual(previous.content, "before upgrade")
        self.assertIsNone(previous.span_id)
        first = self.store.claim_job(queued.job_id)
        self.restart()
        second = self.store.claim_job(queued.job_id)
        self.store.record_trace(first, "model_start", "late invalid attempt")
        self.store.record_trace(second, "model_start", "new", attributes={"round": 2, "secret": "hidden"})
        rows = self.store.history.events(queued.root_job_id, previous.seq, 100)
        event, = [item for item in rows if item.kind == "model_start"]
        self.assertEqual(event.attempt, 2)
        self.assertEqual(event.attributes, {"round": 2})
        self.assertEqual(event.content, "new")

    def test_old_inbox_and_plans_survive_migration(self):
        path = self.path.with_name("legacy.db")
        with connect(path) as db:
            db.execute("""
                CREATE TABLE inbox (seq BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, dest TEXT, payload TEXT);
                CREATE TABLE study_plans (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    session_id TEXT, reply_id TEXT, plan TEXT, UNIQUE(session_id, reply_id)
                );
                INSERT INTO inbox (dest, payload) VALUES ('chat', '{"hint":"old letter","source":"member"}');
                INSERT INTO study_plans VALUES (1, 'chat', 'old-reply', 'old plan');
            """)
        store = StudyStore(path)
        self.addCleanup(store.close)
        store.recover_jobs()
        store.recover_jobs()
        job, = store.pending_jobs()
        self.assertEqual(store.unread_mail(job)[0][1].hint, "old letter")
        self.assertEqual(store.latest_plan("chat"), "old plan")


def exercise(minutes: int) -> str:
    """Return an exercise for the requested duration."""
    return f"练习预算 {minutes} 分钟"


class ApplicationTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.db"
        self.tool = FunctionTool(exercise, name=EXERCISE_TOOL_NAME, is_read_only=True)
        self.model = ScriptedModel(study_response)
        self.store = StudyStore(self.path)
        self.service = create_study_service(self.store, {self.tool.name: self.tool}, self.model)

    async def asyncTearDown(self):
        await self.service.shutdown()
        self.store.close()

    async def restart(self):
        await self.service.shutdown()
        self.store.close()
        self.store = StudyStore(self.path)
        self.service = create_study_service(self.store, {self.tool.name: self.tool}, self.model)
        self.service.start()

    async def wait_for(self, condition):
        async with asyncio.timeout(5):
            while not (value := condition()):
                await asyncio.sleep(0.01)
            return value

    def park_legacy_plan(self, session: str, plan: str, *, snapshot_only: bool = False):
        state = AgentState(session_id=session, reply_id="legacy-plan")
        state.append_context(STUDY_TEAM.entry.name, [ToolCallBlock(
            id="legacy-save", name=SAVE_TOOL, input=json.dumps({"plan": plan}), state=ToolCallState.ASKING,
        )])
        if snapshot_only:
            self.store.save(state)
            return
        job = self.store.enqueue_message(session, "制定学习计划", None)
        self.store.finish_job(self.store.claim_job(job.job_id), "waiting_approval", state)
        return job

    async def test_roles_only_receive_the_shared_tools_they_select(self):
        write_tool = FunctionTool(exercise, name=EXERCISE_TOOL_NAME)
        unused_tool = FunctionTool(exercise, name="unused_tool")
        self.service = create_study_service(
            self.store, {tool.name: tool for tool in (write_tool, unused_tool)}, self.model,
        )
        job = self.store.enqueue_message("chat", "制定学习计划", None)
        leader = self.store.claim_job(job.job_id)
        for role in STUDY_TEAM.members:
            self.store.send_mail(leader, member_key("chat", role.name), "leader", "work", role.role_id)

        for item in (leader, *self.store.pending_jobs()):
            role = STUDY_TEAM.role_for(item)
            with self.subTest(role=role.role_id):
                config = self.service.runtime.configure(item)
                tools = {schema["function"]["name"] for schema in await config.toolkit.get_tool_schemas()}
                self.assertNotIn(unused_tool.name, tools)
                self.assertEqual("ask_user" in tools, item == leader)
                self.assertEqual(SAVE_TOOL in tools, role == plan_agent.ROLE)
                self.assertEqual(RECALL_TOOL in tools, role == plan_agent.ROLE)
                self.assertEqual(ASK_REQUESTER_TOOL in tools, item != leader)
                self.assertEqual(config.mailbox is not None, item != leader)
                if item == leader:
                    self.assertIn(plan_agent.ROLE.load_description(), config.system_prompt)
                    self.assertNotIn(plan_agent.ROLE.load_prompt(), config.system_prompt)
                self.assertEqual(write_tool.name in tools, role.role_id == "exercise")
                self.assertEqual(self.service.runtime.retryable(item), role.role_id != "exercise")

    async def test_same_member_handles_multiple_assignments_and_reports(self):
        member = exercise_agent.ROLE.name

        def respond(messages, tools):
            if not any(schema["function"]["name"] == ASK_TOOL for schema in tools):
                return study_response(messages, tools)
            reports = [letter_text(block).partition("\n")[2] for msg in messages for block in msg.content
                       if isinstance(block, HintBlock) and block.source == member]
            results = [block for msg in messages for block in msg.content
                       if isinstance(block, ToolResultBlock)]
            if any(result.name == SAVE_TOOL for result in results):
                return text_response("审批已处理。")
            if len(reports) == 3:
                if any(isinstance(b, ToolCallBlock) and b.name == ASK_TOOL and
                       json.loads(b.input).get("to") == PLAN_MEMBER for m in messages for b in m.content):
                    return text_response("已交由计划管理员处理。")
                return delegate_plan("\n".join(reports))
            if len(reports) == 2 and len(results) == 2:
                return call_tools(tool_call(ASK_TOOL, to=member, brief="追加 30 分钟练习。", assignment_no=3))
            if results:
                return text_response("等成员回信。")
            return call_tools(
                tool_call(ASK_TOOL, to=member, brief="设计 10 分钟练习。"),
                tool_call(ASK_TOOL, to=member, brief="设计 20 分钟练习。", assignment_no=2),
                # 同一编号、同一内容是重复投递。不同查询即便撞号也应独立处理。
                tool_call(ASK_TOOL, to=member, brief="设计 20 分钟练习。", assignment_no=2),
            )

        self.model.respond = respond
        self.service.start()
        accepted = await self.service.ask("chat", "制定分阶段学习计划")
        approval = await self.wait_for(lambda: self.service.get_session("chat").pending)
        self.assertEqual(approval.root_job_id, accepted.root_job_id)
        self.assertEqual(approval.plans, ["练习预算 10 分钟\n练习预算 20 分钟\n练习预算 30 分钟"])
        children = self.store.children(self.store.get_job(accepted.job_id))
        assignments = [job for job in children if job.actor_session_key == member_key("chat", member)]
        self.assertEqual([job.status for job in assignments], ["succeeded"] * 3)
        self.assertTrue(all(self.store.has_delivery(job, f"report:{job.job_id}") for job in assignments))
        await self.service.decide("chat", Decision(reply_id=approval.reply_id, approved=True))
        await self.wait_for(lambda: self.service.get_job("chat", accepted.root_job_id).status == "succeeded")
        self.assertEqual(self.store.latest_plan("chat"), approval.plans[0])

    async def test_recovery_replays_saved_assignments_and_reports_duplicates(self):
        await self._check_assignment_recovery(takeover=False)

    async def test_worker_takeover_replays_assignments_and_fences_previous_worker(self):
        await self._check_assignment_recovery(takeover=True)

    async def _check_assignment_recovery(self, *, takeover: bool):
        member = exercise_agent.ROLE.name
        leader = STUDY_TEAM.entry.name
        question = "制定两项练习"
        job = self.store.enqueue_message("chat", question, None)
        active = self.store.claim_job(job.job_id)
        state = self.store.load("chat")
        state.context.append(UserMsg("user", question, metadata={ROOT_METADATA: active.root_job_id}))
        first = tool_call(ASK_TOOL, to=member, brief="设计 10 分钟练习。")
        second = tool_call(ASK_TOOL, to=member, brief="设计 20 分钟练习。", assignment_no=2)
        state.append_context(leader, [first, second])
        tag_reply(state, active)
        self.store.bind_input(active, state, [])
        # 模拟第一封信已提交，进程在保存工具结果前退出。
        dest = member_key("chat", member)
        self.assertTrue(self.store.send_mail(active, dest, leader, "设计 10 分钟练习。", f"assign:{member}"))
        seen_results = []

        def respond(messages, tools):
            if not any(schema["function"]["name"] == ASK_TOOL for schema in tools):
                return study_response(messages, tools)
            seen_results.append({
                block.id: block.output if isinstance(block.output, str) else "\n".join(item.text for item in block.output)
                for msg in messages for block in msg.content
                if isinstance(block, ToolResultBlock) and block.name == ASK_TOOL
            })
            return text_response("等成员回信。")

        self.model.respond = respond
        if takeover:
            previous_store = self.store
            self.addCleanup(previous_store.close)
            self.addAsyncCleanup(self.service.shutdown)
            self.store = StudyStore(self.path)
            self.service = create_study_service(self.store, {self.tool.name: self.tool}, self.model)
            self.assertIsNone(self.store.claim_job(active.job_id))
            self.store.recover_jobs(now=active.lease_until)
            replacement = self.store.claim_job(active.job_id)
            self.assertNotEqual(replacement.owner_id, active.owner_id)
            with self.assertRaises(JobStopped):
                previous_store.send_mail(active, dest, leader, "过期执行补发", f"assign-next:3:{member}")
            await self.service.runtime.run(replacement)
            self.service.start()
        else:
            await self.restart()
        await self.wait_for(lambda: self.service.get_job("chat", job.root_job_id).status == "succeeded")
        self.assertEqual(self.store.get_job(job.job_id).attempts, 2)
        self.assertIn("本次未新增投递", seen_results[0][first.id])
        self.assertIn("已投递", seen_results[0][second.id])
        assignments = [item for item in self.store.children(job) if item.actor_session_key == dest]
        self.assertEqual([item.status for item in assignments], ["succeeded", "succeeded"])
        self.assertTrue(all(self.store.has_delivery(item, f"report:{item.job_id}") for item in assignments))

    async def test_member_can_ask_requester_then_continue_same_root(self):
        member = exercise_agent.ROLE.name
        latest_review = []

        def respond(messages, tools):
            available = {schema["function"]["name"] for schema in tools}
            blocks = [b for m in messages for b in m.content]
            if EXERCISE_TOOL_NAME in available:
                if any(isinstance(b, HintBlock) and "沿用原练习，时长 5 分钟" in letter_text(b) for b in blocks):
                    return text_response("练习预算 5 分钟")
                return call_tools(tool_call(ASK_REQUESTER_TOOL, question="练习时长是多少？", progress="已拟定练习。"))
            if ASK_TOOL not in available:
                return study_response(messages, tools)
            reports = [letter_text(b) for b in blocks if isinstance(b, HintBlock) and b.source == member]
            # 并发分工的首封回信可能先于其他成员抵达。最后一次汇总必须同时看到两位发件人。
            if reports:
                latest_review[:] = messages
            if len(reports) == 1:
                if any(isinstance(b, ToolCallBlock) and b.name == ASK_TOOL
                       and json.loads(b.input).get("assignment_no") == 2 for b in blocks):
                    return text_response("已追加分工。")
                self.assertIn("待补充信息", reports[0])
                self.assertIn("已拟定练习", reports[0])
                return call_tools(tool_call(ASK_TOOL, to=member, assignment_no=2, brief="沿用原练习，时长 5 分钟。"))
            if len(reports) == 2:
                return text_response(reports[-1])
            return study_response(messages, tools)

        self.model.respond = respond
        self.service.start()
        turn = await self.service.ask("chat", "制定 15 分钟学习计划")
        await self.wait_for(lambda: not self.service.get_session("chat").busy)
        self.assertEqual(self.store.get_job(turn.root_job_id).status, "succeeded")
        self.assertIn("练习预算 5 分钟", self.service.get_session("chat").messages[-1].text)
        replies = [e for e in self.service.job_events("chat", turn.root_job_id)
                   if e.actor == member and e.kind == "report"]
        self.assertEqual([e.status for e in replies], ["need_information", "completed"])
        formatted = json.dumps(await self.model.formatter.format(latest_review), ensure_ascii=False)
        for role in STUDY_TEAM.members:
            if role == plan_agent.ROLE:
                continue
            self.assertIn(f"信箱来信（发件人：{role.name}）", formatted)

    async def test_plan_approval_belongs_to_plan_member(self):
        self.service.start()
        turn = await self.service.ask("chat", "制定 5 分钟学习计划")
        pending = await self.wait_for(lambda: self.service.get_session("chat").pending)
        actor = member_key("chat", PLAN_MEMBER)
        self.assertEqual(self.store.waiting_job("chat", pending.reply_id).actor_session_key, actor)
        self.assertFalse(self.store.load("chat").has_awaiting_tool_calls())
        self.assertIsNone(self.store.latest_plan("chat"))
        receipt = await self.service.decide("chat", Decision(reply_id=pending.reply_id, approved=True))
        self.assertEqual(self.store.get_job(receipt.job_id).actor_session_key, actor)
        await self.wait_for(lambda: self.store.get_job(turn.root_job_id).status == "succeeded")
        self.assertEqual(self.store.latest_plan("chat"), pending.plans[0])

    async def test_approval_card_is_isolated_and_survives_restart(self):
        inputs = []

        def respond(messages, tools):
            if tools:
                return study_response(messages, tools)
            inputs.append([msg.get_text_content() for msg in messages if msg.role == "user"])
            return text_response('{"title":"保存今日安排？","summary":"将练习安排写入当前会话。"}')

        self.model.respond = respond
        self.service.start()
        await self.service.ask("chat", "仅在历史出现的内容")
        await self.wait_for(lambda: not self.service.get_session("chat").busy)
        turn = await self.service.ask("chat", "制定 20 分钟计划")
        await self.wait_for(lambda: (p := self.service.get_session("chat").pending) and p.title == "保存今日安排？")
        pending = self.service.get_session("chat").pending
        self.assertEqual(pending.summary, "将练习安排写入当前会话。")
        self.assertEqual(len(inputs), 1)
        data, = inputs[0]
        self.assertNotIn("仅在历史出现的内容", data)
        context = json.loads(data)
        self.assertEqual(context["request"], "制定 20 分钟计划")
        self.assertIn(SAVE_TOOL, context["actions"])
        self.assertEqual(context["preview"], pending.plans)
        await self.restart()
        self.assertEqual(self.service.get_session("chat").pending, pending)
        await self.service.decide("chat", Decision(reply_id=pending.reply_id, approved=False))
        await self.wait_for(lambda: self.store.get_job(turn.root_job_id).status == "succeeded")
        self.assertIsNone(self.store.latest_plan("chat"))
        self.assertEqual(len(inputs), 1)

    async def test_approval_invalid_copy_preserves_preview(self):
        def respond(messages, tools):
            if not tools:
                return text_response('{"title":"","summary":"无效","plans":["篡改内容"]}')
            return study_response(messages, tools)

        self.model.respond = respond
        self.service.start()
        turn = await self.service.ask("chat", "制定 20 分钟计划")
        pending = await self.wait_for(lambda: self.service.get_session("chat").pending)
        self.assertEqual(pending.title, "确认执行这项操作？")
        self.assertIn("练习预算 20 分钟", pending.plans[0])
        await self.service.decide("chat", Decision(reply_id=pending.reply_id, approved=True))
        await self.wait_for(lambda: self.store.get_job(turn.root_job_id).status == "succeeded")
        self.assertEqual(self.store.latest_plan("chat"), pending.plans[0])

    async def test_card_timeout_falls_back(self):
        async def stall(*args, **kwargs):
            await asyncio.Event().wait()

        with patch("core.agents.approval.CARD_TIMEOUT", 0.02), patch(
            "core.agents.model_calls.Agent.reply", side_effect=stall,
        ) as reply, self.assertLogs("core.agents.approval", level="WARNING") as logs:
            copy = await describe_approval(
                self.model, request="处理任务", actor="执行者", actions={"write": "写入"}, preview=["内容"],
            )
        self.assertIsNone(copy)
        reply.assert_awaited_once()
        self.assertIn("TimeoutError", logs.output[0])

    async def test_clarification_restart_repeat_and_approval(self):
        def respond(messages, tools):
            if not any(schema["function"]["name"] == ASK_TOOL for schema in tools):
                return study_response(messages, tools)
            results = [block for msg in messages for block in msg.content if isinstance(block, ToolResultBlock)]
            if not results:
                return call_tools(tool_call("ask_user", question="学习多久？", options=[
                    {"id": "a", "label": "10 分钟"}, {"id": "b", "label": "20 分钟"},
                ]))
            if len(results) == 1:
                self.assertIn("10 分钟", results[0].output)
                return call_tools(tool_call("ask_user", question="最想练习什么？"))
            if len(results) == 2:
                self.assertIn("独立练习", results[1].output)
                return delegate_plan("10 分钟独立练习")
            return text_response("已处理。")

        self.model.respond = respond
        self.service.start()
        turn = await self.service.ask("chat", "先问清楚再制定计划", "clarify-original")
        first = await self.wait_for(lambda: self.service.get_session("chat").clarification)
        self.assertEqual(self.store.get_job(turn.root_job_id).status, "waiting_user_input")
        await self.restart()
        self.assertEqual(self.service.get_session("chat").clarification, first)
        choice = Answer(reply_id=first.reply_id, tool_call_id=first.tool_call_id, kind="choice", value="a")
        with self.assertRaises(SessionConflict):
            await self.service.ask("chat", "跳过问题")
        with self.assertRaises(JobConflict):
            await self.service.answer("other", choice)
        with self.assertRaises(JobConflict):
            await self.service.answer("chat", choice.model_copy(update={"value": "unknown"}))
        accepted = await self.service.answer("chat", choice)
        self.assertEqual(accepted.root_job_id, turn.root_job_id)
        self.assertEqual(accepted.job_id, turn.job_id)
        self.assertNotEqual(accepted.turn_id, turn.turn_id)
        self.assertEqual(await self.service.ask("chat", "先问清楚再制定计划", "clarify-original"), turn)
        second = await self.wait_for(lambda: self.service.get_session("chat").clarification)
        self.assertEqual(second.reply_id, first.reply_id)
        self.assertNotEqual(second.tool_call_id, first.tool_call_id)
        self.assertEqual(second.options, [])
        self.assertEqual(await self.service.answer("chat", choice), accepted)
        with self.assertRaises(JobConflict):
            await self.service.answer("chat", choice.model_copy(update={"value": "b"}))
        await self.service.shutdown()
        await self.service.answer("chat", Answer(
            reply_id=second.reply_id, tool_call_id=second.tool_call_id, kind="text", value="独立练习",
        ))
        await self.restart()
        pending = await self.wait_for(lambda: self.service.get_session("chat").pending)
        self.assertEqual(pending.root_job_id, turn.root_job_id)
        self.assertIsNone(self.store.latest_plan("chat"))
        view = self.service.get_session("chat")
        self.assertEqual([m.text for m in view.messages if m.role == "user"],
                         ["先问清楚再制定计划", "10 分钟", "独立练习"])
        await self.service.decide("chat", Decision(reply_id=pending.reply_id, approved=True))
        await self.wait_for(lambda: self.store.get_job(turn.root_job_id).status == "succeeded")
        self.assertEqual(self.store.latest_plan("chat"), "10 分钟独立练习")

    async def test_clarification_before_member_assignment(self):
        member = exercise_agent.ROLE.name

        def respond(messages, tools):
            if not any(schema["function"]["name"] == ASK_TOOL for schema in tools):
                return study_response(messages, tools)
            blocks = [b for msg in messages for b in msg.content]
            results = {b.name: b.output for b in blocks if isinstance(b, ToolResultBlock)}
            if SAVE_TOOL in results:
                return text_response("已处理。")
            if "ask_user" not in results:
                return call_tools(tool_call("ask_user", question="练习多久？", options=[
                    {"id": "short", "label": "10 分钟"}, {"id": "long", "label": "20 分钟"},
                ]))
            if ASK_TOOL not in results:
                return call_tools(tool_call(ASK_TOOL, to=member, brief=f"设计 {results['ask_user']}的练习。"))
            report = next((letter_text(b) for b in blocks if isinstance(b, HintBlock) and b.source == member), None)
            asked_to_save = any(isinstance(b, ToolCallBlock) and b.name == ASK_TOOL
                                and json.loads(b.input).get("to") == PLAN_MEMBER for b in blocks)
            if report and not asked_to_save:
                return delegate_plan(report)
            return text_response("已处理。")

        self.model.respond = respond
        self.service.start()
        async with asyncio.timeout(5), aclosing(self.service.events("chat", "")) as events:
            self.assertEqual((await anext(events))["type"], "snapshot")
            turn = await self.service.ask("chat", "先问时长再安排练习")
            async for event in events:
                if event["type"] == "clarification":
                    item = event["data"]
                    break
        self.assertEqual(item["root_job_id"], turn.root_job_id)
        answer = Answer(reply_id=item["reply_id"], tool_call_id=item["tool_call_id"],
                        kind="text", value="17 分钟", request_id="custom")
        await self.service.answer("chat", answer)
        pending = await self.wait_for(lambda: self.service.get_session("chat").pending)
        self.assertEqual(pending.root_job_id, turn.root_job_id)
        self.assertIn("练习预算 17 分钟", pending.plans[0])
        self.assertIsNone(self.store.latest_plan("chat"))
        await self.service.decide("chat", Decision(reply_id=pending.reply_id, approved=False))
        await self.wait_for(lambda: self.store.get_job(turn.root_job_id).status == "succeeded")
        self.assertIsNone(self.store.latest_plan("chat"))

    async def test_legacy_approval_then_clarification_survives_restart(self):
        def respond(messages, tools):
            if not tools:
                return study_response(messages, tools)
            results = [b for msg in messages for b in msg.content if isinstance(b, ToolResultBlock)]
            if any(b.name == "ask_user" for b in results):
                return text_response("已收到补充信息。")
            if any(b.name == SAVE_TOOL for b in results):
                return call_tools(tool_call("ask_user", question="还有什么补充？"))
            return call_tools(tool_call(SAVE_TOOL, plan="原学习计划"))

        self.model.respond = respond
        self.service.start()
        for approved in (False, True):
            session = f"chat-{approved}"
            turn = self.park_legacy_plan(session, "原学习计划")
            pending = await self.wait_for(lambda: self.service.get_session(session).pending)
            await self.service.decide(session, Decision(reply_id=pending.reply_id, approved=approved))
            question = await self.wait_for(lambda: self.service.get_session(session).clarification)
            self.assertEqual(question.root_job_id, turn.root_job_id)
            self.assertEqual(self.store.latest_plan(session), "原学习计划" if approved else None)
            self.assertFalse(any(j.status == "waiting_approval" for j in self.store.session_jobs(session)))
            await self.restart()
            self.assertEqual(self.service.get_session(session).clarification, question)
            await self.service.answer(session, Answer(
                reply_id=question.reply_id, tool_call_id=question.tool_call_id, kind="text", value="没有",
            ))
            await self.wait_for(lambda: self.store.get_job(turn.root_job_id).status == "succeeded")
            self.assertIn("已收到补充信息。", [m.text for m in self.service.get_session(session).messages])

    async def test_second_member_approval_in_same_reply_is_independent(self):
        def respond(messages, tools):
            if not tools:
                return study_response(messages, tools)
            results = [b for msg in messages for b in msg.content if isinstance(b, ToolResultBlock)]
            if sum(b.name == SAVE_TOOL for b in results) == 1:
                return call_tools(tool_call(SAVE_TOOL, plan="修改的学习计划"))
            return study_response(messages, tools)

        self.model.respond = respond
        self.service.start()
        turn = await self.service.ask("chat", "制定计划")
        pending = await self.wait_for(lambda: self.service.get_session("chat").pending)
        await self.service.decide("chat", Decision(reply_id=pending.reply_id, approved=False))
        second = await self.wait_for(lambda: self.service.get_session("chat").pending)
        self.assertEqual(second.reply_id, pending.reply_id)
        self.assertNotEqual(second.tool_call_id, pending.tool_call_id)
        await self.service.decide("chat", Decision(
            reply_id=second.reply_id, tool_call_id=second.tool_call_id, approved=False))
        await self.wait_for(lambda: self.store.get_job(turn.root_job_id).status == "succeeded")
        self.assertIsNone(self.service.get_session("chat").pending)
        self.assertFalse(self.store.load("chat").has_awaiting_tool_calls())
        self.assertIsNone(self.store.latest_plan("chat"))
        self.model.respond = study_response
        fresh = await self.service.ask("chat", "如何创建虚拟环境")
        await self.wait_for(lambda: self.store.get_job(fresh.root_job_id).status == "succeeded")

    async def test_cancel_clarification_releases_coordinator(self):
        self.model.respond = lambda messages, tools: call_tools(tool_call("ask_user", question="请说明目标"))
        self.service.start()
        turn = await self.service.ask("chat", "先询问目标")
        question = await self.wait_for(lambda: self.service.get_session("chat").clarification)
        await self.service.cancel("chat", turn.root_job_id)
        self.assertIsNone(self.service.get_session("chat").clarification)
        with self.assertRaises(JobConflict):
            await self.service.answer("chat", Answer(
                reply_id=question.reply_id, tool_call_id=question.tool_call_id, kind="text", value="旧回答",
            ))
        self.model.respond = study_response
        fresh = await self.service.ask("chat", "如何创建虚拟环境")
        await self.wait_for(lambda: self.store.get_job(fresh.root_job_id).status == "succeeded")

    async def test_cancel_queued_answer_before_restart(self):
        self.model.respond = lambda messages, tools: call_tools(tool_call("ask_user", question="学习多久？"))
        self.service.start()
        turn = await self.service.ask("chat", "先问时长")
        question = await self.wait_for(lambda: self.service.get_session("chat").clarification)
        await self.service.shutdown()
        accepted = await self.service.answer("chat", Answer(
            reply_id=question.reply_id, tool_call_id=question.tool_call_id, kind="text", value="5 分钟",
        ))
        await self.service.cancel("chat", turn.root_job_id)
        self.model.respond = study_response
        await self.restart()
        self.assertEqual(self.store.get_job(accepted.job_id).status, "cancelled")
        self.assertFalse(self.store.load("chat").has_awaiting_tool_calls())
        fresh = await self.service.ask("chat", "如何创建虚拟环境")
        await self.wait_for(lambda: self.store.get_job(fresh.root_job_id).status == "succeeded")

    async def test_restart_approval_and_repeated_decision(self):
        turn = await self.service.ask("chat", "帮我制定一份 20 分钟的学习计划", "messages")
        await self.restart()
        pending = await self.wait_for(lambda: self.service.get_session("chat").pending)
        self.assertEqual(pending.root_job_id, turn.root_job_id)
        self.assertIn("20 分钟", pending.plans[0])
        await self.restart()
        choice = Decision(reply_id=pending.reply_id, approved=True, request_id="decision")
        decision = await self.service.decide("chat", choice)
        await self.restart()
        await self.wait_for(lambda: self.service.get_job("chat", turn.root_job_id).status == "succeeded")
        self.assertEqual(await self.service.decide("chat", choice), decision)
        with connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM study_plans").fetchone()["count"], 1)
        db.close()

    async def test_save_failure_is_visible_and_releases_session(self):
        self.service.start()
        turn = await self.service.ask("chat", "制定学习计划")
        approval = await self.wait_for(lambda: self.service.get_session("chat").pending)
        with patch.object(self.store, "save_plan", side_effect=psycopg.OperationalError("write failed")):
            await self.service.decide("chat", Decision(reply_id=approval.reply_id, approved=True))
            await self.wait_for(lambda: self.service.get_job("chat", turn.root_job_id).status in {
                "succeeded", "failed",
            })
        self.assertEqual(self.service.get_job("chat", turn.root_job_id).status, "failed")
        self.assertIsNone(self.store.latest_plan("chat"))
        await self.service.ask("chat", "创建虚拟环境")

    async def test_exhausted_approval_releases_session(self):
        self.service.start()
        turn = await self.service.ask("chat", "制定学习计划")
        approval = await self.wait_for(lambda: self.service.get_session("chat").pending)
        await self.service.shutdown()
        decision = await self.service.decide("chat", Decision(reply_id=approval.reply_id, approved=True))
        for _ in range(3):
            self.assertIsNotNone(self.store.claim_job(decision.job_id))
            self.store.recover_jobs(now=time() + 1000)
        self.assertEqual(self.service.get_job("chat", turn.root_job_id).status, "interrupted")
        self.assertFalse(self.store.load("chat").has_awaiting_tool_calls())
        self.assertIsNone(self.service.get_session("chat").pending)
        await self.service.ask("chat", "创建虚拟环境")

    async def test_cancel_after_coordinator_finished_and_restart(self):
        began = asyncio.Event()

        async def slow_exercise(minutes: int) -> str:
            """Wait for the cancellation test."""
            began.set()
            await asyncio.Event().wait()
            return str(minutes)

        self.tool = FunctionTool(slow_exercise, name=EXERCISE_TOOL_NAME, is_read_only=True)
        await self.restart()
        turn = await self.service.ask("chat", "制定学习计划")
        await self.wait_for(began.is_set)
        root = self.service.get_job("chat", turn.root_job_id)
        self.assertEqual(root.status, "running")
        self.assertEqual(self.service.get_job("chat", turn.job_id).status, "succeeded")
        await self.service.cancel("chat", root.job_id)
        await self.restart()
        self.assertEqual(self.service.get_job("chat", root.job_id).status, "cancelled")
        direct = await self.service.ask("chat", "如何创建虚拟环境")
        await self.wait_for(lambda: self.service.get_job("chat", direct.root_job_id).status == "succeeded")

    async def test_already_saved_plan_is_reconciled(self):
        await self.restart()
        plan = await self.service.ask("chat", "制定一份 40 分钟学习计划")
        pending = await self.wait_for(lambda: self.service.get_session("chat").pending)
        await self.service.shutdown()
        receipt = await self.service.decide("chat", Decision(reply_id=pending.reply_id, approved=True))
        decision = self.store.claim_job(receipt.job_id)
        # Simulate process exit after the tool's transaction and before its result checkpoint.
        self.store.save_plan("chat", pending.reply_id, pending.plans[0], decision)
        await self.restart()
        await self.wait_for(lambda: self.service.get_job("chat", plan.root_job_id).status == "succeeded")
        self.assertIsNone(self.service.get_session("chat").pending)
        with connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM study_plans").fetchone()["count"], 1)
        db.close()

    async def test_legacy_awaiting_approval_can_be_adopted(self):
        self.park_legacy_plan("chat", "升级前待保存的计划", snapshot_only=True)
        self.service.start()
        pending = self.service.get_session("chat").pending
        self.assertIsNone(self.service.get_session("chat").pending.root_job_id)
        receipt = await self.service.decide("chat", Decision(reply_id=pending.reply_id, approved=True))
        await self.wait_for(lambda: self.service.get_job("chat", receipt.root_job_id).status == "succeeded")
        self.assertIsNotNone(self.store.latest_plan("chat"))

    async def test_successive_plans_have_separate_approvals(self):
        began, resume = asyncio.Event(), asyncio.Event()

        async def delayed_exercise(minutes: int) -> str:
            """Keep the first member active while another request arrives."""
            began.set()
            await resume.wait()
            return f"练习预算 {minutes} 分钟"

        self.tool = FunctionTool(delayed_exercise, name=EXERCISE_TOOL_NAME, is_read_only=True)
        await self.restart()
        first = await self.service.ask("chat", "制定一份 31 分钟学习计划")
        await self.wait_for(began.is_set)
        with self.assertRaises(SessionConflict):
            await self.service.ask("chat", "制定一份 42 分钟学习计划")
        resume.set()
        for minutes in (31, 42):
            expected = first if minutes == 31 else await self.service.ask("chat", "制定一份 42 分钟学习计划")
            approval = await self.wait_for(lambda: self.service.get_session("chat").pending)
            self.assertEqual(approval.root_job_id, expected.root_job_id)
            self.assertIn(f"{minutes} 分钟", approval.plans[0])
            await self.service.decide("chat", Decision(reply_id=approval.reply_id, approved=False))
            await self.wait_for(lambda: self.service.get_job("chat", expected.root_job_id).status == "succeeded")
        self.assertIsNone(self.store.latest_plan("chat"))

    async def test_interleaved_question_does_not_steal_reports(self):
        began, resume = asyncio.Event(), asyncio.Event()

        async def delayed_exercise(minutes: int) -> str:
            """Wait before returning practice content."""
            began.set()
            await resume.wait()
            return f"练习预算 {minutes} 分钟"

        self.tool = FunctionTool(delayed_exercise, name=EXERCISE_TOOL_NAME, is_read_only=True)
        await self.restart()
        plan = await self.service.ask("chat", "制定一份 23 分钟学习计划")
        await self.wait_for(began.is_set)
        with self.assertRaises(SessionConflict):
            await self.service.ask("chat", "如何创建虚拟环境")
        direct = await self.service.ask("other", "如何创建虚拟环境")
        await self.wait_for(lambda: self.service.get_job("other", direct.root_job_id).status == "succeeded")
        resume.set()
        pending = await self.wait_for(lambda: self.service.get_session("chat").pending)
        self.assertEqual(pending.root_job_id, plan.root_job_id)
        self.assertIn("23 分钟", pending.plans[0])
        await self.service.cancel("chat", plan.root_job_id)
        self.assertIsNone(self.service.get_session("chat").pending)

    async def test_generation_and_replay_window(self):
        old = InMemoryConversationBus("chat")
        await old.emit("activity", {"old": True})
        async with aclosing(old.listen("", lambda: {})) as events:
            cursor = (await anext(events))["id"]
        bus = InMemoryConversationBus("chat")
        for _ in range(REPLAY_WINDOW + 2):
            await bus.emit("activity", {})
        async with aclosing(bus.listen(cursor, lambda: {"busy": False})) as events:
            first = await anext(events)
            self.assertEqual(first["type"], "snapshot")
            self.assertEqual(first["data"], {"busy": False})
            await bus.emit("done", {})
            self.assertEqual((await anext(events))["type"], "done")
        async with aclosing(bus.listen(f"{bus.generation}:1", lambda: {})) as events:
            self.assertEqual((await anext(events))["type"], "snapshot")
        async with aclosing(bus.listen(first["id"], lambda: {})) as events:
            self.assertEqual((await anext(events))["type"], "done")

    async def test_stream_route_replaces_stale_generation(self):
        app = create_app(storage_factory=storage_for(self.path))
        endpoint = next(route.endpoint for route in app.routes if route.path == "/api/sessions/{session_id}/stream")
        await self.service.ask("chat", "创建虚拟环境")
        request = SimpleNamespace(headers={"last-event-id": "previous-process:1"})
        response = await endpoint("chat", request, SubscriptionService(self.service.subscriptions))
        async with aclosing(response.body_iterator) as events:
            frame = await anext(events)
            self.assertIn("event: snapshot\n", frame)
            self.assertIn(f"id: {self.service.get_bus('chat').generation}:", frame)
            self.assertIn('"status": "queued"', frame)


class HttpContractTests(TestCase):
    def test_accept_and_job_lookup(self):
        model = ScriptedModel(study_response)
        model.client = SimpleNamespace(close=AsyncMock())
        with TemporaryDirectory() as temp:
            app = create_app(storage_factory=storage_for(Path(temp) / "api.db"), settings=RuntimeSettings(bus="memory"))
            with patch("bootstrap.resources.build_model", return_value=model), TestClient(app) as client:
                self.assertEqual(client.get("/api/team").json(), {
                    "leader": "Leader", "members": [], "modes": ["react", "plan", "auto"],
                })
                self.assertEqual(client.get("/api/sessions/chat::member").status_code, 422)
                self.assertEqual(client.post("/api/sessions/chat/messages", json={
                    "text": "test", "mode": "invalid",
                }).status_code, 422)
                self.assertNotIn("学习计划", client.get("/").text)
                accept = {"text": "如何创建虚拟环境", "request_id": "retry"}
                answer = {"reply_id": "expired", "tool_call_id": "old", "kind": "text", "value": " "}
                self.assertEqual(client.post("/api/sessions/chat/answer", json=answer).status_code, 422)
                answer["value"] = "10 分钟"
                self.assertEqual(client.post("/api/sessions/chat/answer", json=answer).status_code, 409)
                result = client.post("/api/sessions/chat/messages", json=accept)
                self.assertEqual(result.status_code, 202, result.text)
                root = result.json()["root_job_id"]
                self.assertEqual(client.post("/api/sessions/chat/messages", json=accept).json(), result.json())
                self.assertEqual(client.post("/api/sessions/chat/messages", json={
                    **accept, "text": "一个不同的问题",
                }).status_code, 409)
                self.assertEqual(client.get(f"/api/sessions/chat/jobs/{root}").status_code, 200)
                self.assertEqual(client.get("/api/sessions/chat/jobs").json()[0]["job_id"], root)
                self.assertEqual(client.get(f"/api/sessions/chat/jobs/{root}/events").status_code, 200)
                self.assertEqual(client.get(f"/api/sessions/other/jobs/{root}/events").status_code, 404)
                self.assertEqual(client.get(f"/api/sessions/other/jobs/{root}").status_code, 404)
                self.assertEqual(client.post(f"/api/sessions/other/jobs/{root}/cancel").status_code, 404)
