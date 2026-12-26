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
                self.p, body, None if mode == "text" else self.library.path(ref), 10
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
                    self.input_prompt, (IDENTITY if mode == "bot" else "") + "cloud"
                )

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
        ]:
            with self.assertRaises(Problem):
                parameters({"prompt": "x", "extra": extra}, self.p, "text")
        with self.assertRaises(Problem):
            await self.library.store(b"not an image")
        for url in ["file:///test", "https://127.0.0.1/x", "https://[::1]/x"]:
            with self.assertRaises(Problem):
                await asyncio.wait_for(output_bytes({"url": url}), 2)
