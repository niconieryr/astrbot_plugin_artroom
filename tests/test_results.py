"""Native tool blocks and durable, isolated edit references."""

import base64
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mcp.types import CallToolResult, ImageContent, TextContent
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_artroom.images import Problem, parameters
from astrbot_plugin_artroom.library import Library
from astrbot_plugin_artroom.numbering import ImageSession, chat_request, decode_upload
from astrbot_plugin_artroom.results import PREVIEW_BUDGET, image_result, native_opening


class ChatRequests(unittest.TestCase):
    def test_public_ids_are_exact_and_ordered(self):
        refs = ["P7K3M9Q2", "P8D3KM52"]
        data = chat_request("edit", "change", refs)
        self.assertEqual(data["image_number"], refs[0])
        self.assertEqual(data["reference_images"], refs[1:])
        session = ImageSession("room", unified=True)
        session.targets = {refs[0]: {"key": "avatar"}, refs[1]: {"key": "selfie"}}
        self.assertEqual(session.select(refs[0], "room")["key"], "avatar")
        for invalid in (1, "1", "P7K3M9Q3", "V7K3M9Q2", "A7K3M9Q2"):
            with self.assertRaises(Problem):
                session.select(invalid, "room")
        with self.assertRaises(Problem):
            session.select(refs[0], "other")

    def test_image_order_and_prompt_follow_the_selected_mode(self):
        for mode, stored, base, extras, rule in (
            ("draw", "text", None, [8, 3, 5], "共 3 张输入图"),
            ("selfie", "bot", None, [8, 3, 5], "共 4 张输入图"),
            ("edit", "edit", 8, [3, 5], "共 3 张输入图"),
        ):
            with self.subTest(mode=mode):
                numbers = [8, 3, 5]
                body = chat_request(mode, "描述", numbers)
                self.assertEqual(numbers, [8, 3, 5])
                self.assertEqual(body["mode"], stored)
                self.assertEqual(body["image_number"], base)
                self.assertEqual(body["reference_images"], extras)
                _, wire = parameters(body, {"model": "test"}, stored, "固定人设")
                self.assertIn(rule, wire["prompt"])
                self.assertEqual("固定人设" in wire["prompt"], mode == "selfie")
                self.assertEqual("待修改的底图" in wire["prompt"], mode == "edit")
                self.assertNotIn("images", wire)

    def test_empty_selection_and_explicit_single_edit(self):
        for mode in ("draw", "selfie", "edit"):
            body = chat_request(mode, "test")
            self.assertEqual(body, chat_request(mode, "test", []))
            self.assertIsNone(body["image_number"])
            self.assertEqual(body["reference_images"], [])
        single = chat_request("edit", "test", [4])
        self.assertEqual(single["image_number"], 4)
        self.assertEqual(single["reference_images"], [])

    def test_malformed_edit_never_becomes_an_implicit_edit(self):
        for bad in (False, 0, {}, "1", [None], [0, 3], [True], [2.5], ["3"], [[1]]):
            with self.subTest(images=bad), self.assertRaises(Problem):
                chat_request("edit", "改背景", bad)
        for mode in ("text", "bot", "", None, []):
            with self.assertRaises(Problem):
                chat_request(mode, "test")

    def test_input_limit_includes_persona_and_edit_base(self):
        for mode, limit in (("draw", 16), ("selfie", 15), ("edit", 16)):
            images = list(range(1, limit + 1))
            body = chat_request(mode, "test", images)
            parameters(body, {"model": "test"}, body["mode"])
            with self.assertRaises(Problem):
                too_many = chat_request(mode, "test", images + [17])
                parameters(too_many, {"model": "test"}, body["mode"])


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

    async def test_native_opening_is_optional_and_scoped_to_drawing(self):
        ns = SimpleNamespace
        names = ("artroom",)

        def call(name, content):
            return ns(
                role="assistant",
                tool_calls=[ns(function=ns(name=name))],
                content=content,
            )

        history = [
            call("artroom", "上轮"),
            ns(role="user"),
            call("search", "查资料"),
        ]
        self.assertEqual(native_opening(history, names), "")
        history.append(call("artroom", None))
        self.assertEqual(native_opening(history, names), "")
        history[-1].content = [
            ns(type="think", think="推理"),
            ns(type="text", text="我来试试。"),
            ns(type="text", text="临时提示", _no_save=True),
        ]
        history.extend(
            [
                ns(role="tool"),
                ns(role="user", _turn_continuation=True),
                ns(role="assistant", tool_calls=None, content="画好了。"),
            ]
        )
        opening = native_opening(history, names)
        self.assertEqual(opening, "我来试试。")
        job = await self.lib.enqueue({"prompt": "画花"})
        await self.lib.save_reply(job, "画好了。", opening)
        saved = (await self.lib.job(job))["detail"]
        self.assertEqual(saved["start_message"]["text"], opening)
        self.assertEqual(saved["afterword"]["text"], "画好了。")
        self.assertEqual(saved["prompt"], "画花")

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
        self.assertEqual(await self.lib.check_output(scope, last), last)
        with self.assertRaises(Problem):
            await self.lib.check_output("somebody_else", last)
        with self.assertRaises(Problem):
            await self.lib.check_output(scope, (await self.lib.store(self.raw))["id"])
        for i in range(4):
            other = fields.copy()
            other[i] = "different"
            self.assertFalse(await self.lib.recent_image(self.lib.chat_scope(*other)))
            other[i] = ""
            self.assertFalse(self.lib.chat_scope(*other))

    @staticmethod
    def session(sender="alice", group="group", origin="channel", bot="bot", cid="one"):
        event = SimpleNamespace(
            unified_msg_origin=origin,
            get_self_id=lambda: bot,
            get_sender_id=lambda: sender,
            get_group_id=lambda: group,
        )
        return ImageSession.from_event(event, cid)

    async def test_group_deliveries_and_latest_are_shared_only_in_one_chat(self):
        a = self.session()
        b = self.session(sender="bob")
        self.assertTrue(a.scope)
        self.assertEqual(a.scope, b.scope)
        self.assertFalse(self.session(sender="").scope)
        self.assertFalse(self.session(cid="").scope)
        first, second = [(await self.lib.store(self.raw))["id"] for _ in range(2)]
        await self.lib.remember(a.scope, first)
        self.assertEqual(await self.lib.recent_image(b.scope), first)
        await self.lib.remember(b.scope, second)
        await self.lib.db.close()
        await self.lib.open()
        self.assertEqual(await self.lib.recent_image(a.scope), second)
        a.targets = {1: {"key": first}, 2: {"key": second}}
        self.assertEqual(
            await a.select_many([2, 1], a.scope, self.lib),
            [a.targets[2], a.targets[1]],
        )
        for other in (
            self.session(group="elsewhere"),
            self.session(group="", sender="group"),
            self.session(origin="channel2"),
            self.session(bot="bot2"),
            self.session(cid="two"),
        ):
            self.assertFalse(await self.lib.recent_image(other.scope))
            other.targets = a.targets
            with self.assertRaises(Problem):
                await other.select_many([1], other.scope, self.lib)
            with self.assertRaises(Problem):
                await a.select_many([1], other.scope, self.lib)

    async def test_old_output_requires_matching_origin_bot_conversation_and_author(
        self,
    ):
        old = self.lib.chat_scope("channel", "bot", "one", "alice")
        asset = (await self.lib.store(self.raw))["id"]
        await self.lib.remember(old, asset)
        b = self.session(sender="bob")
        b.targets = {1: {"key": asset}, 2: {"key": "new", "upload": "inline"}}
        with self.assertRaises(Problem):
            await b.select_many([1], b.scope, self.lib)
        b.targets[1]["legacy_sender"] = "alice"
        self.assertEqual(await b.previous_group_output(b.scope, self.lib), asset)
        self.assertEqual(await b.select_many([1], b.scope, self.lib), [b.targets[1]])
        for other in (
            self.session(origin="elsewhere"),
            self.session(bot="different"),
            self.session(cid="two"),
            self.session(group="", sender="bob"),
        ):
            other.targets = b.targets
            with self.assertRaises(Problem):
                await other.select_many([1], other.scope, self.lib)
        b.targets[1]["legacy_sender"] = "bob"
        with self.assertRaises(Problem):
            await b.previous_group_output(b.scope, self.lib)
        self.assertEqual(await self.lib.recent_image(old), asset)

    def test_strict_selections(self):
        session = ImageSession("scope")
        session.targets[1] = {"key": "abc"}
        for n in (1, "1", 1.0):
            self.assertEqual(session.select(n, "scope")["key"], "abc")
        for n in (None, 0, -1, 1.2, True, [], "file", "0", 2):
            with self.assertRaises(Problem):
                session.select(n, "scope")
        with self.assertRaises(Problem):
            session.select(1, "elsewhere")

    async def test_order_and_ownership_of_all_references(self):
        session = ImageSession("scope")
        session.targets = {
            1: {"key": "upload", "upload": "inline"},
            2: {"key": "mine"},
            3: {"key": "other"},
        }
        own = await self.lib.store(self.raw)
        session.targets[2]["key"] = own["id"]
        await self.lib.remember("scope", own["id"])
        selected = await session.select_many([2, 1], "scope", self.lib)
        self.assertEqual([t["key"] for t in selected], [own["id"], "upload"])
        for bad in ([1, 1.0], [1, "1"], [2, 3], [2, 8], [1, True], [1, "file:///x"]):
            with self.assertRaises(Problem):
                await session.select_many(bad, "scope", self.lib)
        with self.assertRaises(Problem):
            await session.select_many([1, 2], "other", self.lib)

    def test_inline_only(self):
        data = base64.b64encode(self.raw).decode("ascii")
        self.assertEqual(decode_upload("data:image/png;base64," + data), self.raw)
        for bad in (
            "file:///private",
            "https://example.org/",
            "data:image/png;base64,!!!!",
            "data:text/plain;base64,aGk=",
        ):
            with self.assertRaises(Problem):
                decode_upload(bad)
