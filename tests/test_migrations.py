"""以最早的 sessions 和 inbox 结构验证增量升级和版本保护。"""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from agentscope.state import AgentState

from tests.support.postgres import TestStorage, connect


class MigrationTests(TestCase):
    def test_pre_version_schema_upgrades_once_and_detects_drift(self):
        directory = self.enterContext(TemporaryDirectory())
        path = Path(directory) / "legacy"
        previous = AgentState(session_id="original").model_dump_json()
        with connect(path) as db:
            db.execute("CREATE TABLE sessions(session_id TEXT PRIMARY KEY, state_json TEXT NOT NULL)")
            db.execute("INSERT INTO sessions VALUES ('original', %s)", (previous,))
            db.execute("""CREATE TABLE inbox(seq BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                           dest TEXT NOT NULL, payload TEXT NOT NULL)""")
        with closing(TestStorage(path)) as upgraded:
            self.assertEqual(upgraded.load("original").session_id, "original")
            job = upgraded.enqueue_message("second", "unaffected", "one")
        with connect(path) as db:
            versions = db.execute("SELECT * FROM schema_migrations ORDER BY version").fetchall()
            self.assertGreaterEqual(len(versions), 5)
        with closing(TestStorage(path)) as reopened:
            self.assertEqual(reopened.get_job(job.job_id).payload["text"], "unaffected")
        with connect(path) as db:
            self.assertEqual(db.execute("SELECT * FROM schema_migrations ORDER BY version").fetchall(), versions)
            db.execute("UPDATE schema_migrations SET checksum='modified' WHERE version=1")
        with self.assertRaisesRegex(RuntimeError, "迁移历史不匹配"):
            TestStorage(path)
