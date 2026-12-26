"""Test image-grounded, single-message follow-ups without a live model."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_artroom.afterword import FALLBACK, comment, sentence


class AfterwordTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.event = SimpleNamespace(
            unified_msg_origin="test",
            get_platform_name=lambda: "webchat",
            get_extra=lambda key: None,
        )
        self.context = SimpleNamespace(
            get_current_chat_provider_id=AsyncMock(return_value="session-model"),
            persona_manager=SimpleNamespace(
                resolve_selected_persona=AsyncMock(
                    return_value=("test", {"prompt": "你是插画师。"}, False)
                )
            ),
            llm_generate=AsyncMock(
                return_value=SimpleNamespace(
                    completion_text="我好喜欢这盏小灯！第二句。"
                )
            ),
        )

    async def test_selfie(self):
        reply = await comment(self.context, self.event, ["result.png"], "bot", "看海")
        self.assertEqual(reply, {"text": "我好喜欢这盏小灯！", "fallback": False})
        self.context.llm_generate.assert_awaited_once()
        params = self.context.llm_generate.await_args.kwargs
        self.assertEqual(params["chat_provider_id"], "session-model")
        self.assertIn("第一人称", params["system_prompt"])
        self.assertIn("你是插画师", params["system_prompt"])
        self.assertIn("看海", params["prompt"])
        self.assertEqual(params["image_urls"], ["result.png"])
        self.assertIsNone(params["tools"])

    async def test_override_and_model_failure(self):
        self.context.llm_generate.side_effect = TimeoutError
        with self.assertLogs(level="WARNING"):
            reply = await comment(
                self.context, self.event, ["out.png"], "edit", "改背景", "vision"
            )
        self.context.get_current_chat_provider_id.assert_not_called()
        self.assertEqual(
            self.context.llm_generate.await_args.kwargs["chat_provider_id"], "vision"
        )
        self.assertEqual(reply, {"text": FALLBACK, "fallback": True})

    def test_output(self):
        self.assertEqual(
            sentence("<think>hidden</think>屋顶积雪了。\n还有一只猫。"), "屋顶积雪了。"
        )
        for value in (
            "",
            "NO_IMAGE",
            "hi [CQ:at,qq=all]",
            "<think>unfinished",
            "x" * 200,
        ):
            self.assertEqual(sentence(value), "")
