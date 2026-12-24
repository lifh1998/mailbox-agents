"""驱动隔离、信件和可见消息增量的契约测试。"""

import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from agentscope.message import AssistantMsg, HintBlock, TextBlock, UserMsg

from core.contracts.checkpoints import Checkpoints, MessageDelta
from core.contracts.sessions import ChatMessage
from core.sdk.checkpoints import AgentScopeCheckpoints
from tests.support.postgres import TestStorage


class CheckpointTests(TestCase):
    def test_importing_postgres_does_not_load_the_sdk(self):
        subprocess.run(
            [sys.executable, "-B", "-c",
             "import sys; from core.adapters.postgres import PostgreSQLStorage; assert 'agentscope' not in sys.modules"],
            cwd=Path(__file__).resolve().parents[2], check=True,
        )

    def test_driver_can_save_other_formats_and_rolls_back_failed_projection(self):
        codec = Mock(spec=Checkpoints)
        state = SimpleNamespace(session_id="room", reply_id=None)
        codec.pending.return_value = None
        codec.encode.return_value = "custom"
        codec.decode.return_value = state
        codec.message_delta.return_value = MessageDelta(
            0, 0, "first", [], lambda _: [(0, ChatMessage(role="user", text="one"))],
        )
        folder = self.enterContext(TemporaryDirectory())
        store = self.enterContext(closing(TestStorage(Path(folder) / "demo", checkpoints=codec)))
        store.save(state)
        codec.encode.return_value = "changed"
        codec.message_delta.side_effect = ValueError("projection")
        with self.assertRaisesRegex(ValueError, "projection"):
            store.save(state)
        self.assertIs(store.load("room"), state)
        self.assertEqual(codec.decode.call_args.args, ("custom", "room"))
        page = store.message_page("room", before=None, limit=10)
        self.assertEqual([item.text for item in page.messages], ["one"])

    def test_only_acknowledged_letters_are_visible_and_edited_prefix_is_rebuilt(self):
        codec = AgentScopeCheckpoints()
        letter = codec.decode_letter(codec.encode_letter("expert", "report"))
        legacy = HintBlock(source="expert", hint=[TextBlock(text="one"), TextBlock(text="two")])
        self.assertEqual(codec.letter_text(legacy.model_dump_json()), "one\ntwo")
        state = codec.empty("room")
        state.context.extend([UserMsg("user", "q"), AssistantMsg("Leader", [letter])])
        first = codec.message_delta(state, None, None)
        self.assertEqual(first.hint_ids, [letter.id])
        self.assertEqual([item.text for _, item in first.messages(set())], ["q"])
        tail = codec.message_delta(state, first.sealed, first.anchor)
        self.assertEqual(tail.start, 1)
        self.assertEqual([(i, m.text) for i, m in tail.messages({letter.id})], [(1, "report")])
        state.context[0].content[0].text = "edited"
        self.assertEqual(codec.message_delta(state, tail.sealed, tail.anchor).start, 0)
