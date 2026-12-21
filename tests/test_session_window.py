"""会话订阅读取有界的任务窗口，历史接口和多活动根的兼容次序不变。"""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from core.agents.snapshots import AgentSnapshot
from core.domain.identity import member_key
from core.domain.plan import Plan, Step
from core.session.queries import SessionQueries
from tests.support.postgres import TestStorage


class SessionWindowTests(TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.store = self.enterContext(closing(TestStorage(Path(temp) / "team.db")))
        self.queries = SessionQueries(self.store, AgentSnapshot.reader(self.store))

    def seed_history(self, count):
        # 为长会话一次性生成归档记录。避免每条历史记录都跨网络插入并读回。
        with self.store.transaction():
            self.store._db.execute("""
                INSERT INTO jobs (job_id, root_job_id, conversation_id, actor_session_key,
                                  kind, status, turn_id, input_json)
                SELECT kind || n, 'root' || n, 'chat', actor, kind, 'succeeded', kind || n,
                       CASE WHEN kind = 'root' THEN json_build_object('text', n::text)::text ELSE '{}' END
                FROM generate_series(0, %s::integer - 1) AS history(n)
                CROSS JOIN (VALUES ('root', NULL), ('message', 'chat'), ('inbox', %s)) AS roles(kind, actor)
                WHERE kind != 'inbox' OR mod(n, 2) = 0
                ORDER BY n
            """, (count, member_key("chat", "A")))

    def test_snapshot_does_not_materialize_archived_jobs(self):
        self.seed_history(1000)
        request = self.store.enqueue_message("chat", "now", None)
        leader = self.store.claim_job(request.job_id)
        self.store.send_mail(leader, member_key("chat", "A"), "Leader", "check", "assign")
        self.store.finish_job(leader, "succeeded")
        self.store.enqueue_message("elsewhere", "other", None)
        selected = []
        query = self.store._jobs.select

        def capture(*args, **kwargs):
            rows = query(*args, **kwargs)
            selected.extend(rows)
            return rows

        with patch.object(self.store._jobs, "select", side_effect=capture):
            view = self.queries.get_session("chat")
        self.assertTrue(view.busy)
        self.assertEqual(view.working, ["A"])
        self.assertEqual([j.question for j in view.jobs], ["now"] + [str(n) for n in range(999, 991, -1)])
        self.assertEqual([j.delegated for j in view.jobs], [True] + [False, True] * 4)
        self.assertEqual({job.job_id for job in selected}, {j.job_id for j in view.jobs} | {
            item.job_id for item in self.store.children(leader) if item.status == "queued"
        })
        self.assertEqual(len(self.queries.list_jobs("chat")), 1001)

    def test_legacy_active_roots_and_pending_plan_use_same_view_as_full_reader(self):
        self.seed_history(10)
        insert = self.store._jobs.insert
        with self.store.transaction():
            first = insert("chat", "root", payload={"mode": "plan"}, status="waiting_approval")
            insert("chat", "inbox", first.job_id, actor=member_key("chat", "A"),
                   status="waiting_approval", payload={"step_id": "s1"}, reply_id="waiting")
            self.store.plans.save(first.job_id, Plan(steps=[
                Step(id="s1", title="Check", agent="A", instruction="check"),
            ]))
            second = insert("chat", "root")
            insert("chat", "inbox", second.job_id, actor=member_key("chat", "B"))
        with patch.object(self.store, "children", side_effect=AssertionError("不应再次读取全部分工")):
            view = self.queries.get_session("chat")
        self.assertEqual([item.job_id for item in view.jobs[:2]], [first.job_id, second.job_id])
        self.assertEqual(view.jobs[0].plan["steps"][0]["status"], "waiting_approval")
        self.assertEqual(view.working, ["A", "B"])
        self.assertEqual(len(view.jobs), 10)

        class LegacyReader:
            def __getattr__(self, name):
                if name == "session_window":
                    raise AttributeError(name)
                return getattr(store, name)

        store = self.store
        legacy = SessionQueries(LegacyReader(), AgentSnapshot.reader(store))
        self.assertEqual(view, legacy.get_session("chat"))
