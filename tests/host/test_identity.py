"""在 FastAPI 入口测试受保护身份与显式演示行为，不连接模型或数据库。"""

import json
import os
import secrets
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient

from app import create_app
from app.settings import RuntimeSettings
from core.contracts.identity import conversation_key, conversation_parts
from core.contracts.sessions import SessionView, TurnAccepted

ROOM = "/api/sessions/room"


class HealthProbeTests(TestCase):
    def test_health_distinguishes_process_database_and_runtime(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "identities.json"
        path.write_text(json.dumps({"alice": sha256(secrets.token_bytes()).hexdigest()}), encoding="utf8")
        probe = Mock(return_value=True)
        store = SimpleNamespace(healthcheck=probe, artifacts=Mock())
        runtime = SimpleNamespace(healthy=True)

        @asynccontextmanager
        async def resources(*args, **kwargs):
            yield SimpleNamespace(store=store, model=None, bus_factory=None, signal=None,
                                  workspace=None, semantic=None, bus_ping=None)

        @asynccontextmanager
        async def team(*args, **kwargs):
            yield SimpleNamespace(sessions=SimpleNamespace(runtime=runtime), members=(), tasks=None, events=None)

        self.enterContext(patch("app.bootstrap.application.open_resources", resources))
        self.enterContext(patch("app.bootstrap.application.TeamApp.open", team))
        with TestClient(create_app(settings=RuntimeSettings(auth_file=path))) as client:
            self.assertEqual(client.get("/health/live").json(), {"status": "alive"})
            self.assertEqual(client.get("/health/ready").json(), {"status": "ready"})
            probe.side_effect = ConnectionError("private database detail")
            with self.assertLogs("app.api.health", level="WARNING") as logs:
                failed = client.get("/health/ready")
            self.assertEqual(failed.status_code, 503)
            self.assertNotIn("private database detail", failed.text + str(logs.output))
            self.assertEqual(client.get("/health/live").status_code, 200)
            probe.side_effect = None
            runtime.healthy = False
            self.assertEqual(client.get("/health/ready").status_code, 503)


class IdentityTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "identities.json"
        self.token = secrets.token_urlsafe(32)
        self.auth = ("alice", self.token)
        self.digest = sha256(self.token.encode()).hexdigest()
        self.path.write_text(json.dumps({"alice": self.digest}), encoding="utf8")
        self.key = conversation_key("alice", "room")
        self.chat = Mock()
        self.chat.get_session.side_effect = lambda key, limit: SessionView(
            user_id=conversation_parts(key)[0], session_id="room", messages=[],
        )
        self.chat.send_message = AsyncMock(return_value=TurnAccepted(
            user_id="alice", session_id="room", job_id="one", root_job_id="root", turn_id="turn",
        ))
        self.workspace = Mock()
        self.workspace.download = AsyncMock(return_value=("example.txt", "example"))
        self.streams = Mock()

        async def stream(*args):
            yield ": ping\n\n"

        self.streams.stream.side_effect = stream

        @asynccontextmanager
        async def open_application(*args, **kwargs):
            yield SimpleNamespace(chat=self.chat, workspace=self.workspace, subscriptions=self.streams)

        self.enterContext(patch("app.factory.open_application", open_application))

    def client(self, *, protected=True):
        settings = RuntimeSettings(auth_file=self.path) if protected else RuntimeSettings()
        return self.enterContext(TestClient(create_app(settings=settings), base_url="https://testserver"))

    def test_demo_retains_client_selected_identity(self):
        client = self.client(protected=False)
        self.assertEqual(client.get("/api/identity").json(), {"authenticated": False, "user_id": None})
        self.assertEqual(client.get(ROOM).json()["user_id"], "local-user")
        self.assertEqual(client.get(ROOM + "?user_id=alice").json()["user_id"], "alice")
        response = client.post(ROOM + "/messages", json={"user_id": "alice", "text": "hello"})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.chat.send_message.await_args.args[0], self.key)

    def test_configured_file_is_mandatory_and_must_contain_unambiguous_digests(self):
        with patch.dict(os.environ, TEAM_AUTH_FILE=str(self.path)):
            self.assertEqual(RuntimeSettings.from_env().auth_file, self.path)
            with TestClient(create_app()) as client:
                self.assertEqual(client.get("/api/identity").status_code, 401)
                self.assertEqual(client.get("/api/identity", auth=self.auth).json()["user_id"], "alice")
        self.path.unlink()
        duplicate = '{"alice":"%s","alice":"%s"}' % (self.digest, self.digest)
        for raw in (None, "{}", "[]", "{", duplicate, json.dumps({"bad/id": self.digest}),
                    json.dumps({"alice": self.token})):
            with self.subTest(missing=raw is None):
                if raw is not None:
                    self.path.write_text(raw, encoding="utf8")
                with self.assertRaisesRegex(ValueError, "TEAM_AUTH_FILE") as error:
                    self.client()
                self.assertNotIn(self.token, str(error.exception))
                self.assertNotIn(self.digest, str(error.exception))

    def test_anonymous_requests_are_challenged_before_body_parsing_and_routing(self):
        client = self.client()
        self.assertEqual(client.get("/health/live").status_code, 200)
        for path in ("/", "/api/identity", "/api/team", ROOM, ROOM + "/stream",
                     ROOM + "/workspace", ROOM + "/workspace/item", ROOM + "/jobs/root/events"):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 401)
                self.assertTrue(response.headers["WWW-Authenticate"].startswith("Basic "))
        response = client.post(ROOM + "/messages", content="{", headers={"Content-Type": "application/json"})
        self.assertEqual(response.status_code, 401)
        for auth in (("alice", "wrong"), ("unknown", self.token), ("alice", self.digest)):
            response = client.get("/api/identity", auth=auth)
            self.assertEqual(response.status_code, 401)
            self.assertNotIn(self.token, response.text)
            self.assertNotIn(self.digest, response.text)
        self.assertEqual(client.get(ROOM, headers={"Authorization": "Basic ?"}).status_code, 401)
        self.streams.stream.assert_not_called()
        self.chat.send_message.assert_not_called()

    def test_server_identity_covers_read_write_download_and_sse(self):
        client = self.client()
        response = client.get("/api/identity", auth=self.auth)
        self.assertEqual(response.json(), {"authenticated": True, "user_id": "alice"})
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(client.get(ROOM, auth=self.auth).json()["user_id"], "alice")
        self.assertEqual(client.get(ROOM + "?user_id=alice", auth=self.auth).status_code, 200)
        self.assertEqual(client.get(ROOM + "/stream", auth=self.auth).text, ": ping\n\n")
        self.assertEqual(self.streams.stream.call_args.args[0], self.key)
        self.assertEqual(client.get(ROOM + "/workspace/item", auth=self.auth).text, "example")
        self.workspace.download.assert_awaited_once_with(self.key, "item")
        sent = client.post(ROOM + "/messages", json={"text": "hello"}, auth=self.auth,
                           headers={"Origin": "https://testserver", "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(sent.status_code, 202)
        self.assertEqual(self.chat.send_message.await_args.args[0], self.key)
        self.assertEqual(client.get(ROOM).status_code, 401)

    def test_identity_mismatch_and_cross_origin_posts_never_reach_services(self):
        client = self.client()
        for path in (ROOM, ROOM + "/stream", ROOM + "/workspace/item", ROOM + "/jobs", "/api/identity"):
            self.assertEqual(client.get(path + "?user_id=bob", auth=self.auth).status_code, 403)
        for path in ("/messages", "/answer", "/decision", "/jobs/id/cancel"):
            response = client.post(ROOM + path, json={"user_id": "bob", "text": "hello"}, auth=self.auth)
            self.assertEqual(response.status_code, 403)
        for headers in ({"Origin": "https://other"}, {"Origin": "null"}, {"Origin": "http://testserver"},
                        {"Origin": "https://testserver:9000"}, {"Sec-Fetch-Site": "cross-site"},
                        {"Referer": "https://other/"}, {"Sec-Fetch-Site": "same-site"}):
            with self.subTest(headers=headers):
                sent = client.post(ROOM + "/messages", json={"text": "hello"}, auth=self.auth, headers=headers)
                self.assertEqual(sent.status_code, 403)
        self.chat.send_message.assert_not_called()
        self.streams.stream.assert_not_called()
        self.workspace.download.assert_not_called()
