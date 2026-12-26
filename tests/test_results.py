"""Native tool blocks and durable, isolated edit references."""

import base64
import io
import sys
import tempfile
import unittest
from pathlib import Path

from mcp.types import CallToolResult, ImageContent, TextContent
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_artroom.library import Library
from astrbot_plugin_artroom.results import PREVIEW_BUDGET, image_result


class ResultTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lib = Library(Path(tmp.name))
        await self.lib.open()
        buf = io.BytesIO()
        Image.new("RGB", (12, 10), "green").save(buf, "PNG")
        self.raw = buf.getvalue()

    async def asyncTearDown(self):
        await self.lib.db.close()

    async def test_image_result(self):
        asset = await self.lib.store(self.raw)
        result = image_result([self.lib.path(asset)], "bot")
        self.assertIsInstance(result, CallToolResult)
        image, note = result.content
        self.assertIsInstance(image, ImageContent)
        self.assertEqual(image.mimeType, "image/png")
        self.assertEqual(base64.b64decode(image.data), self.raw)
        self.assertIsInstance(note, TextContent)
        self.assertIn("第一人称", note.text)
        self.assertIn("不要再次发图", note.text)
        self.assertNotIn(str(self.lib.root), note.text)

    async def test_large_preview_preserves_original(self):
        buf = io.BytesIO()
        Image.new("RGBA", (1250, 1050), "purple").save(buf, "PNG", compress_level=0)
        original = buf.getvalue()
        self.assertGreater(len(original), 2 * 1024 * 1024)
        path = self.lib.path(await self.lib.store(original))
        result = image_result([path], "edit")
        block = result.content[0]
        data = base64.b64decode(block.data)
        self.assertEqual(block.mimeType, "image/webp")
        self.assertLessEqual(len(data), PREVIEW_BUDGET)
        with Image.open(io.BytesIO(data)) as preview:
            self.assertEqual(preview.size, (1250, 1050))
        self.assertEqual(path.read_bytes(), original)

    async def test_edit_chain_and_reopen(self):
        fields = ["origin", "bot", "conversation", "sender"]
        scope = self.lib.chat_scope(*fields)
        last = ""
        for _ in range(3):
            self.assertEqual(await self.lib.recent_image(scope), last)
            detail = {"ref": last, "mode": "edit" if last else "text"}
            job = await self.lib.enqueue(detail)
            asset = await self.lib.store(self.raw, job)
            await self.lib.finish(job, detail, "done")
            await self.lib.remember(scope, asset["id"])
            await self.lib.save_reply(job, "我喜欢这棵树。")
            saved = (await self.lib.job(job))["detail"]
            self.assertEqual(saved["ref"], last)
            self.assertEqual(saved["afterword"]["text"], "我喜欢这棵树。")
            last = asset["id"]
        await self.lib.db.close()
        await self.lib.open()
        self.assertEqual(await self.lib.recent_image(scope), last)
        for i in range(4):
            other = fields.copy()
            other[i] = "different"
            self.assertFalse(await self.lib.recent_image(self.lib.chat_scope(*other)))
            other[i] = ""
            self.assertFalse(self.lib.chat_scope(*other))
