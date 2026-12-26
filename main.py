"""AstrBot entry points. Web and chat share the same durable job queue."""

import asyncio
import time

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.api.web import file_response, json_response, request

from .images import (
    MAX_FILE,
    Problem,
    field,
    generate,
    metadata,
    output_bytes,
    parameters,
)
from .library import Library, pack

NAME = "astrbot_plugin_artroom"


class ArtRoom(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.library = Library(StarTools.get_data_dir(NAME))
        self.pending = set()
        self.slots = asyncio.Semaphore(
            max(1, min(4, int(config.get("parallelism", 2))))
        )
        self.closed = False

    async def initialize(self):
        await self.library.open()
        for action in (
            "settings",
            "gallery",
            "detail",
            "jobs",
            "preview",
            "download",
            "record",
            "save",
            "select",
            "favorite",
            "upload",
            "create",
        ):
            method = (
                "POST"
                if action in {"save", "select", "favorite", "upload", "create"}
                else "GET"
            )
            self.context.register_web_api(
                f"/{NAME}/{action}",
                self.handler(action),
                [method],
                "光绘画室 · " + action,
            )

    def handler(self, action):
        async def view():
            try:
                if self.closed:
                    raise Problem("画室正在重载，请稍后刷新。")
                result = await self.route(action)
                if action in ("download", "record"):
                    return result
                return json_response(
                    {"status": "ok", "data": result},
                    headers={"Cache-Control": "no-store"},
                )
            except Problem as exc:
                message = str(exc)
            except (TypeError, ValueError):
                message = "请求参数无效。"
            except Exception as exc:  # noqa: BLE001 - never expose provider or adapter secrets
                logger.error(f"ArtRoom {action}: {type(exc).__name__}")
                message = "操作失败，请检查画室数据目录和服务状态。"
            return json_response({"status": "error", "message": message})

        return view

    async def route(self, action):
        lib = self.library
        if action == "settings":
            return await lib.settings()
        if action == "jobs":
            return {"jobs": await lib.recent()}
        if action == "upload":
            upload = (await request.files()).get("file")
            if not upload:
                raise Problem("请选择参考图。")
            asset = await lib.store(await upload.read(MAX_FILE + 1))
            await lib.select("bot", asset["id"])
            return asset
        if action in {"save", "select", "favorite", "create"}:
            body = await request.json()
            if not isinstance(body, dict):
                raise Problem("请提供 JSON 对象。")
            if action == "save":
                return {"id": await lib.save_provider(body)}
            if action == "select":
                await lib.select(field(body, "name"), field(body, "id"))
                return {"saved": True}
            if action == "favorite":
                asset = await lib.asset(field(body, "id"))
                await lib.db.execute(
                    "UPDATE assets SET favorite=? WHERE id=?",
                    (int(body.get("value") is True), asset["id"]),
                )
                return {"saved": True}
            return {"id": await self.submit(body)}
        args = dict(request.query.items())
        if action == "gallery":
            return await lib.gallery(args)
        key = field(args, "id")
        if action == "preview":
            return {"src": await lib.preview(key, args.get("full") == "1")}
        asset = await lib.asset(key)
        if action == "download":
            path = lib.path(asset)
            return file_response(
                path, filename=path.name, headers={"Cache-Control": "private, no-store"}
            )
        record = {
            "image": asset,
            "job": await lib.job(asset["job"]) if asset["job"] else None,
        }
        if action == "record":
            return json_response(
                record,
                headers={
                    "Content-Disposition": f'attachment; filename="{key}.json"',
                    "Cache-Control": "no-store",
                },
            )
        return record

    async def submit(self, body, source="studio", original="", event=None):
        if self.closed or len(self.pending) >= 12:
            raise Problem("当前任务较多，请稍后再试。")
        lib = self.library
        mode = field(body, "mode", default="text")
        if mode not in ("text", "bot", "edit"):
            raise Problem("未知绘图模式。")
        provider = await lib.provider(
            field(body, "provider") or await lib.setting("provider")
        )
        prompt, payload = parameters(body, provider, mode)
        if provider["key"] in pack(payload) or provider["key"] in original:
            raise Problem("请勿在提示词或参数中填写密钥。")
        ref_id = field(body, "ref") if mode != "text" else ""
        if mode == "bot" and not ref_id:
            ref_id = await lib.setting("bot")
        if mode != "text" and not ref_id:
            raise Problem("请先在工作台设置 Bot 形象或选择参考图。")
        reference = lib.path(await lib.asset(ref_id)) if ref_id else None
        if reference and not reference.is_file():
            raise Problem("参考图文件缺失，请重新选择。")
        detail = {
            "source": source,
            "mode": mode,
            "prompt": prompt,
            "original": original or prompt,
            "provider": {k: v for k, v in provider.items() if k != "key"},
            "route": "/images/edits" if reference else "/images/generations",
            "ref": ref_id,
            "request": payload,
        }
        job = await lib.enqueue(detail)
        task = asyncio.create_task(self.run(job, detail, provider, reference, event))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)
        return job

    async def run(self, job, detail, provider, reference, event):
        lib = self.library
        saved, errors = [], []
        try:
            async with self.slots:
                detail["started"] = time.time()
                await lib.db.execute(
                    "UPDATE jobs SET state='running',detail=? WHERE id=?",
                    (pack(detail), job),
                )
                timeout = max(30, min(900, int(self.config.get("timeout", 300))))
                common, items = await generate(
                    provider, detail["request"], reference, timeout
                )
                detail["response"] = common
                for index, item in enumerate(items):
                    try:
                        raw = await output_bytes(item)
                        info = await lib.store(
                            raw, job, metadata(item, provider["key"]) | {"index": index}
                        )
                        saved.append(info)
                    except Problem as exc:
                        errors.append(str(exc))
                if len(saved) < detail["request"]["n"] and not errors:
                    errors.append("供应商返回的图片数量少于请求数量。")
        except asyncio.CancelledError:
            await lib.finish(job, detail, "interrupted", "插件重载，已保留完成的图片。")
            raise
        except Problem as exc:
            errors.append(str(exc))
        except Exception as exc:  # noqa: BLE001 - never expose provider or adapter secrets
            logger.error(f"ArtRoom {job}: {type(exc).__name__}")
            errors.append("任务处理异常，请核对服务商响应及磁盘空间。")
        state = ("partial" if saved else "failed") if errors else "done"
        await lib.finish(job, detail, state, " ".join(dict.fromkeys(errors)))
        if event:
            try:
                for image in saved:
                    await event.send(event.image_result(str(lib.path(image))))
                if errors:
                    await event.send(event.plain_result("绘图提示 · " + errors[0]))
            except Exception as exc:  # noqa: BLE001 - never expose provider or adapter secrets
                logger.warning(f"ArtRoom delivery {job}: {type(exc).__name__}")

    async def chat(self, event, prompt, mode, source):
        if self.config.get("admin_only", True) and not event.is_admin():
            return "仅管理员可使用绘图功能。"
        try:
            await self.submit(
                {"prompt": prompt, "mode": mode}, source, event.get_message_str(), event
            )
            return "已开始绘制，完成后会在这里发图。"
        except Problem as exc:
            return str(exc)

    @filter.command("生图", alias={"画图"})
    async def draw(self, event: AstrMessageEvent):
        """生图 <提示词>"""
        parts = event.get_message_str().split(maxsplit=1)
        if len(parts) < 2:
            yield event.plain_result("用法：/生图 雨夜的书店，暖色水彩")
            return
        yield event.plain_result(await self.chat(event, parts[1], "text", "command"))

    @filter.command("自拍")
    async def selfie(self, event: AstrMessageEvent):
        """自拍 [场景要求]，使用已保存的 Bot 参考图。"""
        parts = event.get_message_str().split(maxsplit=1)
        prompt = (
            parts[1] if len(parts) > 1 else "在窗边自然地看向镜头，半身自拍，柔和日光。"
        )
        yield event.plain_result(await self.chat(event, prompt, "bot", "command"))

    @filter.llm_tool(name="artroom_draw")
    async def artroom_draw(self, event: AstrMessageEvent, prompt: str, selfie: bool):
        """仅当用户明确要求生成图片或给 Bot 拍照时调用一次。任务完成后自动回图，不要重复提交。

        Args:
            prompt(string): 完整绘图描述，包括场景、动作、构图及用户的风格要求。
            selfie(boolean): 用户想看 Bot 本人或要求自拍时为 true，普通文生图为 false。
        """
        if not self.config.get("allow_tool", True):
            return "绘图工具已关闭。"
        return await self.chat(
            event, prompt, "bot" if selfie is True else "text", "tool"
        )

    async def terminate(self):
        self.closed = True
        tasks = list(self.pending)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.library.db:
            await self.library.db.close()
