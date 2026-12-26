"""AstrBot entry points. Web and chat share the same durable job queue."""

import asyncio
import time
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Reply
from astrbot.api.star import Context, Star, StarTools
from astrbot.api.web import file_response, json_response, request

from .afterword import comment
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
from .reactions import react

NAME = "astrbot_plugin_artroom"
SUBMITTED = NAME + ":submitted"


async def attached_image(event):
    """Only use a platform attachment, never a model-supplied path or URL."""
    chain = event.get_messages()
    pictures = [c for c in chain if isinstance(c, Image)] or [
        c
        for reply in chain
        if isinstance(reply, Reply)
        for c in reply.chain or []
        if isinstance(c, Image)
    ]
    if not pictures:
        raise Problem("没有读到原图，请随消息附上一张图片，或引用含图的消息。")
    if len(pictures) > 1:
        raise Problem("收到了多张图片，请单独发送需要修改的那一张。")

    def read(path):
        with Path(path).open("rb") as f:
            return f.read(MAX_FILE + 1)

    try:
        path = await asyncio.wait_for(pictures[0].convert_to_file_path(), timeout=30)
        return await asyncio.to_thread(read, path)
    except Exception as exc:  # noqa: BLE001 - adapters can include signed file URLs in errors
        logger.warning(f"ArtRoom attachment: {type(exc).__name__}")
        raise Problem("原图读取失败，请重新发送图片。") from None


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
            "identity",
            "select",
            "favorite",
            "upload",
            "create",
        ):
            method = (
                "POST"
                if action
                in {"save", "identity", "select", "favorite", "upload", "create"}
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
        if action in {"save", "identity", "select", "favorite", "create"}:
            body = await request.json()
            if not isinstance(body, dict):
                raise Problem("请提供 JSON 对象。")
            if action == "save":
                return {"id": await lib.save_provider(body)}
            if action == "identity":
                asset_id = field(body, "id")
                await lib.save_identity(asset_id, field(body, "prompt", 4000))
                return {"identity": await lib.identity(asset_id)}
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
        ref_id = field(body, "ref") if mode != "text" else ""
        identity = ""
        if mode == "bot":
            ref_id = ref_id or await lib.setting("bot")
            if not ref_id:
                raise Problem("请先在工作台设置 Bot 形象。")
            identity = field(body, "identity", 4000) or await lib.identity(ref_id)
        prompt, payload = parameters(body, provider, mode, identity)
        if provider["key"] in pack(payload) or provider["key"] in original:
            raise Problem("请勿在提示词或参数中填写密钥。")
        if mode == "edit" and event is not None:
            asset = await lib.store(await attached_image(event), edit_input=True)
            ref_id = asset["id"]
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
        if mode == "bot":
            detail["identity"] = identity
        job = await lib.enqueue(detail)
        task = asyncio.create_task(self.run(job, detail, provider, reference, event))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)
        return job

    async def run(self, job, detail, provider, reference, event):
        delivered = []
        try:
            delivered = await self.render(job, detail, provider, reference, event)
        finally:
            if detail["source"] == "tool":
                await react(event, self.config, "success" if delivered else "failure")
        if event is not None and delivered and self.config.get("afterword", True):
            await self.follow_up(job, detail, event, delivered)

    async def follow_up(self, job, detail, event, paths):
        reply = await comment(
            self.context,
            event,
            paths,
            detail["mode"],
            detail["prompt"],
            self.config.get("afterword_provider", ""),
        )
        try:
            await event.send(event.plain_result(reply["text"]))
            reply["sent"] = True
        except Exception as exc:  # noqa: BLE001 - do not retry uncertain deliveries
            reply["sent"] = False
            logger.warning(f"ArtRoom follow-up {job}: {type(exc).__name__}")
        reply["time"] = time.time()
        detail["afterword"] = reply
        await self.library.db.execute(
            "UPDATE jobs SET detail=? WHERE id=?", (pack(detail), job)
        )

    async def render(self, job, detail, provider, reference, event):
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
        sent = []
        if event is not None:
            try:
                for image in saved:
                    path = str(lib.path(image))
                    await event.send(event.image_result(path))
                    sent.append(path)
                if errors:
                    await event.send(event.plain_result("绘图提示 · " + errors[0]))
            except Exception as exc:  # noqa: BLE001 - never expose provider or adapter secrets
                logger.warning(f"ArtRoom delivery {job}: {type(exc).__name__}")
                return []
        return sent if state == "done" else []

    async def chat(self, event, prompt, mode, source):
        if self.config.get("admin_only", True) and not event.is_admin():
            return "仅管理员可使用绘图功能。"
        if source == "tool" and not self.config.get("allow_tool", True):
            return "绘图工具已关闭。"
        if event.get_extra(SUBMITTED):
            return "这条消息已处理，请勿重复调用绘图工具。"
        event.set_extra(SUBMITTED, True)
        submitted = False
        try:
            if source == "tool":
                await react(event, self.config, "start")
            await self.submit(
                {"prompt": prompt, "mode": mode}, source, event.get_message_str(), event
            )
            submitted = True
        except Problem as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001 - avoid leaking event or provider details
            logger.error(f"ArtRoom submission: {type(exc).__name__}")
            return "未能提交任务，请检查画室状态。"
        finally:
            if source == "tool" and not submitted:
                await react(event, self.config, "failure")
        return "已开始绘制，完成后会在这里发图。"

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

    @filter.command("改图")
    async def edit(self, event: AstrMessageEvent):
        """改图 <修改要求>，随消息附图或引用一张图。"""
        parts = event.get_message_str().split(maxsplit=1)
        if len(parts) < 2:
            yield event.plain_result("请附上或引用一张图，例如 /改图 把背景换成海边")
            return
        yield event.plain_result(await self.chat(event, parts[1], "edit", "command"))

    @filter.llm_tool(name="artroom_draw")
    async def artroom_draw(self, event: AstrMessageEvent, prompt: str):
        """用户明确要求凭文字创作新图时调用一次，完成后自动发图。画你自己用 artroom_selfie，修改来图用 artroom_edit。仅讨论图片或询问能力时不调用。

        Args:
            prompt(string): 根据用户意图写一段完整画面描述，明确主体、动作、环境、构图、光线和风格。保留用户指定的细节和画面文字，省略无关对话。
        """
        return await self.chat(event, prompt, "text", "tool")

    @filter.llm_tool(name="artroom_selfie")
    async def artroom_selfie(self, event: AstrMessageEvent, prompt: str):
        """用户明确想看你本人、自拍或你在某个场景中的样子时调用一次。自动附上你的参考图和固定形象提示词，完成后自动发图。

        Args:
            prompt(string): 用当前对话写一个具体瞬间，交代地点、动作、表情、视角和光线。未指定时自然补全，保留用户要求的换装和画风。避免重复描述固定外貌、虚构另一套人设或粘贴聊天记录。
        """
        return await self.chat(event, prompt, "bot", "tool")

    @filter.llm_tool(name="artroom_edit")
    async def artroom_edit(self, event: AstrMessageEvent, prompt: str):
        """用户明确要求修改随消息发送或引用的原图时调用一次。自动读取图片，完成后自动发图。缺图时请用户补图，不要改用其他工具。

        Args:
            prompt(string): 明确要改的区域、目标效果和应保留的内容。仅改动用户指定的部分，保持其他主体、构图、风格一致。无需填写图片地址或路径。
        """
        return await self.chat(event, prompt, "edit", "tool")

    async def terminate(self):
        self.closed = True
        tasks = list(self.pending)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.library.db:
            await self.library.db.close()
