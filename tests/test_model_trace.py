"""模型追踪只保留可核对的调用信息，不持久化模型请求或原始异常。"""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch, sentinel

from agentscope.event import ModelCallEndEvent, ModelCallStartEvent
from agentscope.message import AssistantMsg, SystemMsg, UserMsg
from agentscope.model import ChatUsage, FinishedReason
from agentscope.types import ReplyFinishedReason
from pydantic import BaseModel

from core.agents.approval import describe_approval
from core.agents.context.compression import ContextCompressor
from core.agents.model_calls import ModelCallError, ModelTrace, StatelessAgent, decide
from core.runtime.events import TurnEvents
from core.team.strategies.react import LeaderPlan
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call


class Choice(BaseModel):
    value: str


class ModelTraceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Mock(spec=["record_trace"])
        self.job = sentinel.job

    @property
    def events(self):
        return self.store.record_trace.call_args_list

    async def test_trace_notifications_are_coalesced_and_failure_does_not_drop_history(self):
        job = Mock(job_id="one", root_job_id="root", turn_id="turn", kind="message")
        bus = Mock(emit=AsyncMock(side_effect=ConnectionError))
        events = TurnEvents(job, self.store, bus, dict)
        config = Mock(required_mail=set())
        with patch("core.runtime.events.monotonic", return_value=1), self.assertLogs("core.runtime.events"):
            await events.observe(ModelCallStartEvent(reply_id="r", model_name="unit"), config, Mock())
            await events.observe(ModelCallEndEvent(reply_id="r", input_tokens=1, output_tokens=2), config, Mock())
        bus.emit.assert_awaited_once()
        self.assertEqual(bus.emit.await_args.args[0], "trace_changed")
        self.assertEqual([event.args[1] for event in self.events], ["model_start", "model_call"])

    def test_zero_usage_failure_and_cutoff_close_each_span_once(self):
        trace = ModelTrace(self.store, self.job, "执行回复", "test-model")
        trace.begin()
        trace.end(FinishedReason.COMPLETED, 0, 0)
        trace.begin()
        trace.fail("TimeoutError")
        trace.begin()
        with self.assertRaisesRegex(ModelCallError, "长度上限"):
            trace.end(FinishedReason.LENGTH, 4, 7)
        trace.fail("ModelCallError")
        self.assertEqual(len(self.events), 6)
        self.assertEqual(len({event.kwargs["key"] for event in self.events}), 6)
        for start, end in zip(self.events[::2], self.events[1::2]):
            self.assertEqual((start.args[1], end.args[1]), ("model_start", "model_call"))
            self.assertEqual(start.kwargs["span_id"], end.kwargs["span_id"])
            self.assertGreaterEqual(end.kwargs["duration_ms"], 0)
            self.assertNotIn("retry_of", start.kwargs["attributes"])
            self.assertNotIn("retry_of", end.kwargs["attributes"])
        usage = self.events[1].kwargs["attributes"]
        self.assertFalse(usage["usage_reported"])
        self.assertNotIn("input_tokens", usage)
        self.assertEqual(self.events[3].kwargs["attributes"]["error_type"], "TimeoutError")
        self.assertEqual(self.events[5].kwargs["status"], "failed")
        self.assertEqual(self.events[5].kwargs["attributes"]["output_tokens"], 7)

    async def test_structured_retry_tracks_both_attempts_and_their_usage(self):
        class Correcting(ScriptedModel):
            count = 0

            async def __call__(self, messages, **kwargs):
                self.count += 1
                args = {} if self.count == 1 else {"value": "private-result"}
                response = call_tools(tool_call("GenerateStructuredOutput", **args))
                response.usage = ChatUsage(10 * self.count, 2, 0.1)
                return response

        model = Correcting(lambda *_: None)
        messages = [SystemMsg("system", "private-system"), UserMsg("user", "private-input")]
        choice = await decide(model, messages, Choice, stage="分类", store=self.store, job=self.job)
        self.assertEqual(choice.value, "private-result")
        self.assertEqual(model.count, 2)
        self.assertNotIn("private-", str(self.events))
        first, second = self.events[1::2]
        self.assertNotEqual(first.kwargs["span_id"], second.kwargs["span_id"])
        self.assertNotIn("retry_of", first.kwargs["attributes"])
        for event in self.events[2:]:
            self.assertEqual(event.kwargs["attributes"]["retry_of"], first.kwargs["span_id"])
            self.assertNotIn("action", event.kwargs["attributes"])
        self.assertEqual((first.kwargs["status"], second.kwargs["status"]), ("failed", "succeeded"))
        self.assertIn("ValidationError", first.args[2])
        self.assertEqual(first.kwargs["attributes"]["input_tokens"], 10)
        self.assertEqual(second.kwargs["attributes"]["input_tokens"], 20)
        self.assertEqual(second.kwargs["attributes"]["model"], "test-model")

    async def test_plain_text_rounds_do_not_imply_a_structured_retry(self):
        class TextAgent:
            async def reply_stream(self, **kwargs):
                for _ in range(2):
                    yield ModelCallStartEvent(reply_id="r", model_name="local")
                    yield ModelCallEndEvent(reply_id="r", input_tokens=4, output_tokens=1)
                yield AssistantMsg("Agent", "ok", finished_reason=ReplyFinishedReason.COMPLETED)

        agent = StatelessAgent("说明", "private")
        with patch.object(StatelessAgent, "_create", return_value=TextAgent()):
            trace = ModelTrace(self.store, self.job, agent.name, "local")
            self.assertEqual(await agent.text(Mock(), [], trace=trace), "ok")
        self.assertEqual([e.kwargs["status"] for e in self.events[1::2]], ["succeeded", "succeeded"])
        self.assertTrue(all("retry_of" not in e.kwargs["attributes"] for e in self.events))

    async def test_leader_exposes_only_the_validated_action_after_correction(self):
        class Correcting(ScriptedModel):
            attempts = 0

            async def __call__(self, messages, **kwargs):
                self.attempts += 1
                draft = {"action": "delegate"}
                if self.attempts == 2:
                    draft["assignments"] = [{"to": "Editor", "brief": "private-assignment"}]
                return call_tools(tool_call("GenerateStructuredOutput", **draft))

        choice = await decide(
            Correcting(lambda *_: None), [SystemMsg("system", "Select"), UserMsg("user", "private-input")],
            LeaderPlan, stage="首步决策", store=self.store, job=self.job,
        )
        self.assertEqual(choice.action, "delegate")
        self.assertEqual(len(self.events), 4)
        self.assertNotIn("private-", str(self.events))
        self.assertTrue(all("action" not in e.kwargs["attributes"] for e in self.events[:-1]))
        self.assertEqual(self.events[-1].kwargs["attributes"]["action"], "delegate")
        self.assertEqual(self.events[-1].kwargs["attributes"]["retry_of"], self.events[1].kwargs["span_id"])

    async def test_invalid_card_logs_fallback_without_preview_or_output(self):
        model = ScriptedModel(lambda *_: text_response("private-output"))
        with self.assertLogs("core.agents.approval", level="WARNING"):
            result = await describe_approval(
                model, request="private-input", actor="Agent", actions={"write": "写入"},
                preview=["private-preview"], store=self.store, job=self.job,
            )
        self.assertIsNone(result)
        self.assertEqual([e.args[1] for e in self.events], ["model_start", "model_call", "approval_summary"])
        self.assertEqual(self.events[-1].kwargs["status"], "fallback")
        self.assertNotIn("private-", str(self.events))

    async def test_summary_failure_records_no_private_material(self):
        class Failing(ScriptedModel):
            async def __call__(self, messages, **kwargs):
                raise RuntimeError("private-detail")

        compressor = ContextCompressor(self.store, self.job, Failing(lambda *_: None))
        self.assertIsNone(await compressor.summarize("压缩", "private-old", [{"text": "private-new"}]))
        self.assertEqual([e.args[1] for e in self.events], ["model_start", "model_call", "context_summary"])
        self.assertEqual(self.events[1].kwargs["status"], "failed")
        self.assertEqual(self.events[-1].kwargs["status"], "fallback")
        self.assertNotIn("private-", str(self.events))
