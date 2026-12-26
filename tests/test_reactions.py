"""Test native status markers without contacting a messaging service."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_artroom.reactions import announce, react


class ReactionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.action = AsyncMock()
        self.event = SimpleNamespace(
            get_platform_name=lambda: "aiocqhttp",
            bot=SimpleNamespace(call_action=self.action),
            message_obj=SimpleNamespace(message_id="-42"),
            plain_result=lambda text: ("plain", text),
            send=AsyncMock(),
        )

    async def test_announcement_is_one_plain_message_even_without_reactions(self):
        await react(self.event, {"reactions": False}, "start")
        note = await announce(self.event, "  等我一下，\n我去找个好角度。 ")
        self.action.assert_not_called()
        self.event.send.assert_awaited_once_with(
            ("plain", "等我一下， 我去找个好角度。")
        )
        self.assertEqual(note["text"], self.event.send.await_args.args[0][1])
        self.assertTrue(note["sent"])
        self.assertGreater(note["time"], 0)

    async def test_no_announcement_for_invalid_text_or_other_platform(self):
        for text in (None, 5, {}, " ", "开\0始", "画" * 121):
            self.assertIsNone(await announce(self.event, text))
        self.event.get_platform_name = lambda: "webchat"
        self.assertIsNone(await announce(self.event, "我来画。"))
        self.event.send.assert_not_called()

    async def test_announcement_failure_is_not_retried(self):
        self.event.send.side_effect = TimeoutError("private")
        with self.assertLogs(level="WARNING") as log:
            note = await announce(self.event, "我来画。")
        self.assertFalse(note["sent"])
        self.assertNotIn("private", str(log.output))
        self.event.send.assert_awaited_once()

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
