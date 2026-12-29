"""Run with python -m unittest discover -s tests in the plugin directory."""

import asyncio
import base64
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp import web
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_artroom.images import (
    IDENTITY,
    Problem,
    endpoint,
    generate,
    metadata,
    output_bytes,
    parameters,
)
from astrbot_plugin_artroom.library import Library


class ImageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.library = Library(Path(tmp.name))
        await self.library.open()
        self.addAsyncCleanup(self.library.db.close)
        buf = io.BytesIO()
        Image.new("RGBA", (30, 42), (84, 116, 240, 128)).save(buf, "PNG")
        self.png = buf.getvalue()
        app = web.Application()
        app.router.add_post("/v1/images/{action}", self.receive)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.p = {
            "base": f"http://127.0.0.1:{runner.addresses[0][1]}/v1",
            "name": "test",
            "model": "mock-image",
            "key": "local-test-only",
        }

    async def receive(self, req):
        self.auth = req.headers["Authorization"]
        if req.match_info["action"] == "edits":
            form = await req.post()
            if "image[]" in form:
                self.assertNotIn("image", form)
                inputs = form.getall("image[]")
                self.inputs = [(part.content_type, part.file.read()) for part in inputs]
                if form["prompt"] == "unsupported":
                    return web.Response(status=422)
            else:
                self.input_image = form["image"].file.read()
            self.input_prompt = form["prompt"]
        else:
            self.body = await req.json()
        return web.json_response(
            {
                "usage": {"total_tokens": 35},
                "secret": "hidden",
                "data": [
                    {
                        "b64_json": base64.b64encode(self.png).decode(),
                        "revised_prompt": "revised",
                        "seed": 71,
                    }
                ],
            }
        )

    async def test_generation_and_edit(self):
        ref = await self.library.store(self.png)
        for mode in ("text", "bot", "edit"):
            _, body = parameters(
                {"prompt": "cloud", "extra": {"seed": 71}}, self.p, mode
            )
            common, items = await generate(
                self.p, body, [] if mode == "text" else [self.library.path(ref)], 10
            )
            self.assertEqual(common, {"usage": {"total_tokens": 35}})
            self.assertEqual(self.auth, "Bearer " + self.p["key"])
            self.assertEqual(await output_bytes(items[0]), self.png)
            self.assertEqual(
                metadata(items[0], self.p["key"]),
                {"seed": 71, "revised_prompt": "revised"},
            )
            if mode == "text":
                self.assertEqual(self.body, body)
            else:
                self.assertEqual(self.input_image, self.png)
                self.assertEqual(
                    self.input_prompt,
                    (IDENTITY + "\n" if mode == "bot" else "") + "cloud",
                )

    async def test_ordered_multipart_and_roles(self):
        buf = io.BytesIO()
        Image.new("RGB", (20, 30), "red").save(buf, "JPEG")
        jpg = buf.getvalue()
        files = [
            self.library.path(await self.library.store(raw)) for raw in (jpg, self.png)
        ]
        for mode, role in (
            ("bot", "图1是角色人设"),
            ("edit", "图1是待修改"),
            ("text", "创作一幅新画面"),
        ):
            prompt, body = parameters(
                {
                    "prompt": "参考图2的构图",
                    "reference_images": [9, 7] if mode == "text" else [7],
                },
                self.p,
                mode,
                "固定形象",
            )
            self.assertIn(role, body["prompt"])
            self.assertTrue(body["prompt"].endswith(prompt))
            self.assertEqual("固定形象" in body["prompt"], mode == "bot")
            self.assertNotIn("reference_images", body)
            await generate(self.p, body, files, 10)
            self.assertEqual(
                self.inputs, [("image/jpeg", jpg), ("image/png", self.png)]
            )
            self.assertEqual(self.input_prompt, body["prompt"])

    async def test_multi_rejected_without_fallback(self):
        files = [
            self.library.path(await self.library.store(self.png)) for _ in range(2)
        ]
        with self.assertRaisesRegex(Problem, "422"):
            await generate(self.p, {"prompt": "unsupported"}, files, 10)
        self.assertEqual(len(self.inputs), 2)
        self.assertFalse(hasattr(self, "input_image") or hasattr(self, "body"))

    def test_input_limit_counts_bot_or_base(self):
        for mode in ("text", "bot", "edit"):
            limit = 16 if mode == "text" else 15
            body = {"prompt": "sky", "reference_images": list(range(1, limit + 1))}
            parameters(body, self.p, mode)
            for bad in (body["reference_images"] + [17], "1,2", {}, 1, False):
                with self.assertRaises(Problem):
                    parameters({**body, "reference_images": bad}, self.p, mode)

    async def test_private_identity_and_chat_inputs(self):
        lib = self.library
        await lib.save_provider(self.p)
        first = await lib.store(self.png)
        second = await lib.store(self.png)
        edit = await lib.store(self.png, edit_input=True)
        await lib.select("bot", first["id"])
        await lib.save_identity(first["id"], "保留圆框眼镜")
        with self.assertRaises(Problem):
            await lib.save_identity(first["id"], self.p["key"])
        before = await lib.settings()
        self.assertEqual(before["identity"], "保留圆框眼镜")
        self.assertNotIn(edit["id"], {a["id"] for a in before["refs"]})
        self.assertEqual((await lib.asset(edit["id"]))["edit_input"], True)
        await lib.select("bot", second["id"])
        self.assertEqual((await lib.settings())["identity"], IDENTITY)
        await lib.select("bot", first["id"])
        self.assertEqual((await lib.settings())["identity"], before["identity"])
        scene = "窗台上看书"
        for mode in ("text", "edit", "bot"):
            _, body = parameters({"prompt": scene}, self.p, mode, before["identity"])
            expected = "保留圆框眼镜\n" + scene if mode == "bot" else scene
            self.assertEqual(body["prompt"], expected)
        await lib.save_identity(first["id"], "")
        self.assertEqual((await lib.settings())["identity"], IDENTITY)

    async def test_snapshot(self):
        lib = self.library
        provider = await lib.save_provider(self.p)
        self.assertNotIn(self.p["key"], json.dumps(await lib.settings()))
        with self.assertRaises(Problem):
            await lib.save_provider(
                {**self.p, "id": provider, "base": "https://example.org", "key": ""}
            )
        ref = await lib.store(self.png)
        await lib.select("bot", ref["id"])
        detail = {
            "ref": ref["id"],
            "provider": {"name": "test", "model": "mock-image"},
            "mode": "bot",
            "prompt": "cloud",
        }
        job = await lib.enqueue(detail)
        saved = await lib.store(self.png, job, {"seed": 42})
        await lib.finish(job, detail, "done")
        await lib.select("bot", "")
        await lib.save_provider({**self.p, "id": provider, "key": "", "model": "other"})
        self.assertEqual((await lib.job(job))["detail"], detail)
        self.assertEqual(
            (await lib.gallery({"q": "cloud", "mode": "bot"}))["items"][0]["id"],
            saved["id"],
        )
        self.assertEqual((await lib.gallery({"q": "other"}))["total"], 0)
        self.assertEqual(self.library.path(saved).read_bytes(), self.png)
        self.assertEqual((await lib.asset(saved["id"]))["response"]["seed"], 42)
        self.assertTrue(
            (await lib.preview(saved["id"], False)).startswith("data:image/webp;")
        )
        with self.assertRaises(Problem):
            await lib.asset("../../private")

    async def test_reject(self):
        for url in [
            "http://example.org",
            "https://example.org/v1?key=a",
            "https://a:b@example.org",
        ]:
            with self.assertRaises(Problem):
                endpoint(url)
        for extra in [
            {"api_key": "test"},
            {"model": "new"},
            {"stream": True},
            {"size": "640x640"},
            {"reference_images": "url"},
        ]:
            with self.assertRaises(Problem):
                parameters({"prompt": "x", "extra": extra}, self.p, "text")
        with self.assertRaises(Problem):
            await self.library.store(b"not an image")
        for url in ["file:///test", "https://127.0.0.1/x", "https://[::1]/x"]:
            with self.assertRaises(Problem):
                await asyncio.wait_for(output_bytes({"url": url}), 2)
