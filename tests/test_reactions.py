"""Test native status markers without contacting a messaging service."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_artroom.reactions import react


class ReactionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.action = AsyncMock()
        self.event = SimpleNamespace(
            get_platform_name=lambda: "aiocqhttp",
            bot=SimpleNamespace(call_action=self.action),
            message_obj=SimpleNamespace(message_id="-42"),
            send=AsyncMock(),
        )

    async def test_original_message(self):
        await react(self.event, {}, "start")
        await react(self.event, {"emoji_success": "99"}, "success")
        self.assertEqual(
            self.action.await_args_list,
            [
                call(
                    "set_msg_emoji_like",
                    message_id=-42,
                    emoji_id=face,
                    emoji_type="1",
                    set=True,
                )
                for face in ("30", "99")
            ],
        )
        self.event.send.assert_not_called()

    async def test_optional(self):
        await react(self.event, {"reactions": False}, "failure")
        await react(self.event, {"emoji_start": ""}, "start")
        self.event.get_platform_name = lambda: "webchat"
        await react(self.event, {}, "success")
        self.action.assert_not_called()
        self.event.get_platform_name = lambda: "onebot"
        self.action.side_effect = TimeoutError
        with self.assertLogs(level="WARNING"):
            await react(self.event, {}, "failure")
        self.assertEqual(self.action.await_args.kwargs["emoji_id"], "67")
        self.event.send.assert_not_called()
