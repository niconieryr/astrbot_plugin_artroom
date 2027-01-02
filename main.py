"""AstrBot entry points. Web and chat share the same durable job queue."""

import asyncio
import time
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Reply
from astrbot.api.star import Context, Star, StarTools
from astrbot.api.web import file_response, json_response, request

from .images import (
    MAX_FILE,
    MAX_INPUTS,
    Problem,
    field,
    generate,
    metadata,
    output_bytes,
    parameters,
    references,
)
from .library import Library, pack
from .numbering import CHAT_MODES, SESSION, ImageSession, chat_request, decode_upload
from .reactions import react
from .results import guidance, image_result, native_opening

NAME = "astrbot_plugin_artroom"
SUBMITTED = NAME + ":submitted"
REPLY_JOB = NAME + ":reply"
TOOL = "artroom"


async def attached_image(event, position=None):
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
        if any(isinstance(c, Reply) for c in chain):
            raise Problem("引用消息里没有读到图片，请直接附图或引用原图。")
        return None
    if position is not None:
        if position >= len(pictures):
            raise Problem("本条消息的图片顺序无法确认，请重新附图。")
        pictures = [pictures[position]]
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
        await self.connect_media()
        # Allow time for queueing and file transfers on this tool only.
        manager = self.context.get_llm_tool_manager()
        tool = manager.get_func(TOOL)
        if tool:
            tool.execution_timeout = self.timeout + 240
            tool.parameters["required"] = ["mode", "prompt"]
            fields = tool.parameters["properties"]
            fields["mode"]["enum"] = list(CHAT_MODES)
            fields["images"].update(items={"type": "string"}, maxItems=MAX_INPUTS)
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
            "material",
            "create",
        ):
            method = (
                "POST"
                if action
                in {
                    "save",
                    "identity",
                    "select",
                    "favorite",
                    "upload",
                    "material",
                    "create",
                }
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
        await self.connect_media()
        lib = self.library
        if action == "settings":
            return await lib.settings()
        if action == "jobs":
            return {"jobs": await lib.recent()}
        if action in {"upload", "material"}:
            upload = (await request.files()).get("file")
            if not upload:
                raise Problem("请选择参考图。")
            asset = await lib.store(
                await upload.read(MAX_FILE + 1), edit_input=action == "material"
            )
            if action == "upload":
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

    @property
    def timeout(self):
        return max(30, min(900, int(self.config.get("timeout", 300))))

    async def connect_media(self):
        lookup = getattr(self.context, "get_registered_star", None)
        plugin = lookup("astrbot_plugin_native_media") if lookup else None
        adapter = getattr(getattr(plugin, "star_cls", None), "media_index", None)
        if callable(adapter):
            await self.library.connect_media(adapter())

    @filter.on_llm_request(priority=10)
    async def hint(self, event: AstrMessageEvent, req):
        if (
            self.closed
            or not self.config.get("allow_tool", True)
            or event.get_extra(SUBMITTED)
            or (self.config.get("admin_only", True) and not event.is_admin())
        ):
            return
        await self.connect_media()
        session = ImageSession.from_event(event, getattr(req.conversation, "cid", None))
        if session.scope:
            event.set_extra(SESSION, session)

    @filter.on_agent_done()
    async def capture_reply(self, event: AstrMessageEvent, run_context, llm_response):
        pending = event.get_extra(REPLY_JOB)
        if not pending or self.closed:
            return
        job, source = pending
        opening = ""
        if source == "tool":
            opening = native_opening(getattr(run_context, "messages", ()), (TOOL,))
        text = ""
        if llm_response and llm_response.role == "assistant":
            text = (llm_response.completion_text or "").strip()
        if text or opening:
            await self.library.save_reply(job, text, opening)
        event.set_extra(REPLY_JOB, None)

    async def chat_sources(self, event, scope, mode, number, numbers):
        """Validate the whole selection against this turn before reading attachments."""
        session = event.get_extra(SESSION)
        explicit = mode == "edit" and number is not None
        selection = ([number] if explicit else []) + numbers
        if selection and not session:
            raise Problem("本轮没有可用的图片编号，请引用图片或附图。")
        targets = (
            await session.select_many(selection, scope, self.library)
            if selection
            else []
        )

        base = parent = ""
        if mode == "edit" and not explicit:
            if targets:
                raise Problem("改图时请把底图编号放在 images 的第一位。")
            raw = await attached_image(event)
            if raw is None:
                base = parent = await self.library.recent_image(scope)
                if not base and session:
                    base = parent = await session.previous_group_output(
                        scope, self.library
                    )
                if not base:
                    raise Problem(
                        "当前对话里没有可续改的画室作品，请附图或引用要修改的图片。"
                    )
            else:
                base = (await self.library.store(raw, edit_input=True))["id"]
                if session:
                    live = [v for v in session.targets.values() if v.get("current")]
                    if len(live) == 1:
                        parent = live[0]["key"]

        assets = []
        for target in targets:
            if "upload" not in target:
                assets.append(target["key"])
                continue
            raw = None
            if "position" in target:
                raw = await attached_image(event, target["position"])
            if raw is None:
                raw = await asyncio.to_thread(decode_upload, target["upload"])
            assets.append((await self.library.store(raw, edit_input=True))["id"])
        if explicit:
            base, parent = assets.pop(0), targets[0]["key"]
        return base, parent, assets

    async def submit(self, body, source="studio", original="", event=None, scope=""):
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
        parent = ""
        extras = references(body, mode)
        if event is not None:
            base, parent, extras = await self.chat_sources(
                event, scope, mode, body.get("image_number"), extras
            )
            if mode == "edit":
                ref_id = base
        elif not all(isinstance(v, str) and v for v in extras):
            raise Problem("请选择有效的参考图。")
        if mode != "text" and not ref_id:
            raise Problem("请先在工作台设置 Bot 形象或选择参考图。")
        ids = ([ref_id] if ref_id else []) + extras
        if len(set(ids)) != len(ids):
            raise Problem("请移除重复的参考图，底图或人设图无需再次添加。")
        inputs = [lib.path(await lib.asset(key)) for key in ids]
        if any(not path.is_file() for path in inputs):
            raise Problem("参考图文件缺失，请重新选择。")
        detail = {
            "source": source,
            "mode": mode,
            "prompt": prompt,
            "original": original or prompt,
            "provider": {k: v for k, v in provider.items() if k != "key"},
            "route": "/images/edits" if inputs else "/images/generations",
            "ref": ref_id,
            "reference_images": extras,
            "media_ids": [lib.index.get("art/" + key) for key in ids]
            if getattr(lib, "index", None)
            else [],
            "request": payload,
        }
        if mode == "bot":
            detail["identity"] = identity
        job = await lib.enqueue(detail)
        task = asyncio.create_task(self.render(job, detail, provider, inputs))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)
        if event is None:
            return job
        images, error = await task
        if not images:
            raise Problem(error or "本次没有生成图片。")
        paths = []
        for image in images:
            path = str(lib.path(image))
            try:
                await event.send(event.image_result(path))
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"ArtRoom delivery {job}: {type(exc).__name__}")
                raise Problem("图片已保存在画廊，但回图失败，请勿重新生成。") from None
            paths.append(path)
        for image in images:
            await lib.remember(scope, image["id"])
        session = event.get_extra(SESSION)
        if session and session.scope == scope:
            session.delivered = {
                "mode": mode,
                "ids": [item["id"] for item in images],
                "parent": parent,
                "prompt": prompt,
                "command": source == "command",
            }
        event.set_extra(REPLY_JOB, (job, source))
        return paths

    async def render(self, job, detail, provider, inputs):
        lib = self.library
        saved, errors = [], []
        try:
            async with self.slots:
                detail["started"] = time.time()
                await lib.db.execute(
                    "UPDATE jobs SET state='running',detail=? WHERE id=?",
                    (pack(detail), job),
                )
                common, items = await generate(
                    provider, detail["request"], inputs, self.timeout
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
        error = " ".join(dict.fromkeys(errors))
        await lib.finish(job, detail, state, error)
        return saved, error

    async def chat(self, event, prompt, mode, source, images=None):
        if self.config.get("admin_only", True) and not event.is_admin():
            return "仅管理员可使用绘图功能。"
        if source == "tool" and not self.config.get("allow_tool", True):
            return "绘图工具已关闭。"
        if event.get_extra(SUBMITTED):
            return "这条消息已处理，请勿重复调用绘图工具。"
        try:
            session = event.get_extra(SESSION)
            if session and not session.unified and isinstance(images, list):
                images = [
                    int(v)
                    if isinstance(v, str)
                    and v.isascii()
                    and v.isdigit()
                    and 0 < len(v) <= 6
                    else v
                    for v in images
                ]
            body = chat_request(mode, prompt, images)
            if session and session.unified:
                for uid in images or []:
                    session.select(uid, session.scope)
        except Problem as exc:
            return str(exc)
        event.set_extra(SUBMITTED, True)
        delivered = False
        try:
            if source == "tool":
                await react(event, self.config, "start")
            origin = event.unified_msg_origin
            manager = self.context.conversation_manager
            req = event.get_extra("provider_request")
            conversation = getattr(req, "conversation", None)
            cid = getattr(conversation, "cid", None)
            if not cid:
                cid = await manager.get_curr_conversation_id(origin)
            if not cid and source == "command":
                cid = await manager.new_conversation(origin)
            session = ImageSession.from_event(event, cid)
            scope = session.scope
            if scope and not event.get_extra(SESSION):
                event.set_extra(SESSION, session)
            paths = await self.submit(
                body, source, event.get_message_str(), event, scope
            )
            delivered = True
            if source == "tool":
                return await asyncio.to_thread(image_result, paths, body["mode"])
            if not self.config.get("afterword", True):
                return None
            if await manager.get_curr_conversation_id(origin) != cid:
                return None
            conversation = await manager.get_conversation(origin, cid)
            if conversation:
                return event.request_llm(
                    prompt=event.get_message_str(),
                    image_urls=paths,
                    conversation=conversation,
                    system_prompt=guidance(body["mode"]),
                )
            return None
        except Problem as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001 - avoid leaking event or provider details
            logger.error(f"ArtRoom chat: {type(exc).__name__}")
            if delivered:
                return "图片已发送，但本轮无法查看成图，请勿重复生成。"
            return "绘图任务处理异常，请先检查画室记录，避免重复扣费。"
        finally:
            if source == "tool":
                await react(event, self.config, "success" if delivered else "failure")

    async def command(self, event, prompt, mode):
        if self.config.get("admin_only", True) and not event.is_admin():
            yield event.plain_result("仅管理员可使用绘图功能。")
            return
        yield event.plain_result("已开始绘制，完成后会在这里发图。")
        result = await self.chat(event, prompt, mode, "command")
        if result is not None:
            yield event.plain_result(result) if isinstance(result, str) else result

    @filter.command("生图", alias={"画图"})
    async def draw(self, event: AstrMessageEvent):
        """生图 <提示词>"""
        parts = event.get_message_str().split(maxsplit=1)
        if len(parts) < 2:
            yield event.plain_result("用法：/生图 雨夜的书店，暖色水彩")
            return
        async for result in self.command(event, parts[1], "draw"):
            yield result

    @filter.command("自拍")
    async def selfie(self, event: AstrMessageEvent):
        """自拍 [场景要求]，使用已保存的 Bot 参考图。"""
        parts = event.get_message_str().split(maxsplit=1)
        prompt = (
            parts[1] if len(parts) > 1 else "在窗边自然地看向镜头，半身自拍，柔和日光。"
        )
        async for result in self.command(event, prompt, "selfie"):
            yield result

    @filter.command("改图")
    async def edit(self, event: AstrMessageEvent):
        """改图 <修改要求>，附图、引用或继续修改当前对话的上一张作品。"""
        parts = event.get_message_str().split(maxsplit=1)
        if len(parts) < 2:
            yield event.plain_result("请附上或引用一张图，例如 /改图 把背景换成海边")
            return
        async for result in self.command(event, parts[1], "edit"):
            yield result

    @filter.llm_tool(name=TOOL)
    async def artroom(
        self,
        event: AstrMessageEvent,
        mode: str,
        prompt: str,
        images: list[str] | None = None,
    ):
        """用户明确要求画图、自拍或改图时调用一次，完成后自动发图。仅讨论图片或询问能力时不调用。结合上下文和发言人选图，指代不明时先确认。

        Args:
            mode(string): draw 创作新图，可用参考图。selfie 画你自己或换装自拍，自动附上人设图和固定形象。edit 修改已有图片，包括修改之前的自拍。
            prompt(string): 写明主体、动作、场景、光线、风格和要保留的细节。按实际传图顺序从图1编号，不沿用聊天编号。selfie 的图1始终是你，例如“图1的我穿图2的外套”。edit 的图1是底图，只改指定部分。
            images(array[string]): 原样填写图片标签中的 P 开头完整编号，禁止猜测、使用顺序号或从提示词图1推断编号。要画头像先调用 qq_avatar 获取本人的头像，引用消息的附图不代表头像。只剩摘要时先用 native_media_review 回看，沿用原编号。draw 全部作参考，最多16张。selfie 只填辅助图，最多15张。edit 首张是底图，后续是参考图。不重复。指定图片取不到时请用户重发，不得换图。没有指定素材时可省略，draw 纯文字，selfie 仅人设，edit 按附图、引用图、最近作品顺序选择。
        """
        return await self.chat(event, prompt, mode, "tool", images)

    async def terminate(self):
        self.closed = True
        tasks = list(self.pending)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.library.db:
            await self.library.db.close()
