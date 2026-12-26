"""AstrBot entry points. Web and chat share the same durable job queue."""

import asyncio
import time
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.agents import TextPart
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Reply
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
from .numbering import SESSION, ImageSession, decode_upload
from .reactions import announce, react
from .results import HINT, guidance, image_result

NAME = "astrbot_plugin_artroom"
SUBMITTED = NAME + ":submitted"
REPLY_JOB = NAME + ":reply"
TOOLS = ("artroom_draw", "artroom_selfie", "artroom_edit")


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
        # Keep the timeout local to these tools; include queue and file transfer time.
        manager = self.context.get_llm_tool_manager()
        for name in TOOLS:
            tool = manager.get_func(name)
            if tool:
                tool.execution_timeout = self.timeout + 240
                # AstrBot 4.30's decorator supplies properties but no required list.
                tool.parameters["required"] = ["prompt", "start_message"]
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

    @property
    def timeout(self):
        return max(30, min(900, int(self.config.get("timeout", 300))))

    @staticmethod
    def scope(event, cid):
        return Library.chat_scope(
            event.unified_msg_origin, event.get_self_id(), cid, event.get_sender_id()
        )

    @filter.on_llm_request(priority=10)
    async def hint(self, event: AstrMessageEvent, req):
        if (
            self.closed
            or not self.config.get("allow_tool", True)
            or event.get_extra(SUBMITTED)
            or (self.config.get("admin_only", True) and not event.is_admin())
        ):
            return
        scope = self.scope(event, getattr(req.conversation, "cid", None))
        if scope:
            event.set_extra(SESSION, ImageSession(scope))
        if await self.library.recent_image(scope):
            req.extra_user_content_parts.append(TextPart(text=HINT).mark_as_temp())

    @filter.on_agent_done()
    async def capture_reply(self, event: AstrMessageEvent, run_context, llm_response):
        job = event.get_extra(REPLY_JOB)
        if (
            not job
            or self.closed
            or not llm_response
            or llm_response.role != "assistant"
        ):
            return
        text = (llm_response.completion_text or "").strip()
        if text:
            await self.library.save_reply(job, text)
            event.set_extra(REPLY_JOB, None)

    async def edit_source(self, event, scope, number):
        session = event.get_extra(SESSION)
        key = ""
        if number is not None:
            if not session:
                raise Problem("本轮没有可用的图片编号，请引用图片或附图。")
            target = session.select(number, scope)
            key = target["key"]
            if "upload" not in target:
                return await self.library.check_output(scope, key), key
            raw = None
            if "position" in target:
                raw = await attached_image(event, target["position"])
            if raw is None:
                raw = await asyncio.to_thread(decode_upload, target["upload"])
        else:
            raw = await attached_image(event)
            if raw is None:
                recent = await self.library.recent_image(scope)
                if not recent:
                    raise Problem(
                        "当前对话里没有你上一张作品，请附图或引用要修改的图片。"
                    )
                return recent, recent
            if session:
                live = [v for v in session.targets.values() if v.get("current")]
                if len(live) == 1:
                    key = live[0]["key"]
        asset = await self.library.store(raw, edit_input=True)
        return asset["id"], key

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
        if mode == "edit" and event is not None:
            ref_id, parent = await self.edit_source(
                event, scope, body.get("image_number")
            )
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
        opening = body.get("start_message") if source == "tool" else None
        job = await lib.enqueue(detail)
        task = asyncio.create_task(
            self.render(job, detail, provider, reference, event, opening)
        )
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
        event.set_extra(REPLY_JOB, job)
        return paths

    async def render(self, job, detail, provider, reference, event, opening):
        lib = self.library
        saved, errors = [], []
        try:
            if event and isinstance(opening, str) and provider["key"] not in opening:
                message = await announce(event, opening)
                if message:
                    detail["start_message"] = message
            async with self.slots:
                detail["started"] = time.time()
                await lib.db.execute(
                    "UPDATE jobs SET state='running',detail=? WHERE id=?",
                    (pack(detail), job),
                )
                common, items = await generate(
                    provider, detail["request"], reference, self.timeout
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

    async def chat(
        self, event, prompt, mode, source, image_number=None, start_message=""
    ):
        if self.config.get("admin_only", True) and not event.is_admin():
            return "仅管理员可使用绘图功能。"
        if source == "tool" and not self.config.get("allow_tool", True):
            return "绘图工具已关闭。"
        if event.get_extra(SUBMITTED):
            return "这条消息已处理，请勿重复调用绘图工具。"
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
            scope = self.scope(event, cid)
            if scope and not event.get_extra(SESSION):
                event.set_extra(SESSION, ImageSession(scope))
            paths = await self.submit(
                {
                    "prompt": prompt,
                    "mode": mode,
                    "image_number": image_number,
                    "start_message": start_message,
                },
                source,
                event.get_message_str(),
                event,
                scope,
            )
            delivered = True
            if source == "tool":
                return await asyncio.to_thread(image_result, paths, mode)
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
                    system_prompt=guidance(mode),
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
        async for result in self.command(event, parts[1], "text"):
            yield result

    @filter.command("自拍")
    async def selfie(self, event: AstrMessageEvent):
        """自拍 [场景要求]，使用已保存的 Bot 参考图。"""
        parts = event.get_message_str().split(maxsplit=1)
        prompt = (
            parts[1] if len(parts) > 1 else "在窗边自然地看向镜头，半身自拍，柔和日光。"
        )
        async for result in self.command(event, prompt, "bot"):
            yield result

    @filter.command("改图")
    async def edit(self, event: AstrMessageEvent):
        """改图 <修改要求>，附图、引用或继续修改自己的上一张作品。"""
        parts = event.get_message_str().split(maxsplit=1)
        if len(parts) < 2:
            yield event.plain_result("请附上或引用一张图，例如 /改图 把背景换成海边")
            return
        async for result in self.command(event, parts[1], "edit"):
            yield result

    @filter.llm_tool(name="artroom_draw")
    async def artroom_draw(
        self, event: AstrMessageEvent, prompt: str, start_message: str = ""
    ):
        """用户明确要求凭文字创作新图时调用一次，完成后自动发图。画你自己用 artroom_selfie，修改来图用 artroom_edit。仅讨论图片或询问能力时不调用。

        Args:
            prompt(string): 根据用户意图写一段完整画面描述，明确主体、动作、环境、构图、光线和风格。保留用户指定的细节和画面文字，省略无关对话。
            start_message(string): 开画前直接发给对方的一句简短原话。按当前人设自然接话，不超过120字。不写提示词、不提前描述成图，不在正文重复。
        """
        return await self.chat(
            event, prompt, "text", "tool", start_message=start_message
        )

    @filter.llm_tool(name="artroom_selfie")
    async def artroom_selfie(
        self, event: AstrMessageEvent, prompt: str, start_message: str = ""
    ):
        """用户明确想看你本人、自拍或你在某个场景中的样子时调用一次。自动附上你的参考图和固定形象提示词，完成后自动发图。

        Args:
            prompt(string): 用当前对话写一个具体瞬间，交代地点、动作、表情、视角和光线。未指定时自然补全，保留用户要求的换装和画风。避免重复描述固定外貌、虚构另一套人设或粘贴聊天记录。
            start_message(string): 拍照前直接发给对方的一句简短原话。按当前人设用第一人称自然接话，不超过120字。不写提示词、不提前描述照片，不在正文重复。
        """
        return await self.chat(
            event, prompt, "bot", "tool", start_message=start_message
        )

    @filter.llm_tool(name="artroom_edit")
    async def artroom_edit(
        self,
        event: AstrMessageEvent,
        prompt: str,
        image_number: int | None = None,
        start_message: str = "",
    ):
        """用户要改图、换背景或续改时调用一次。指定某张时从本轮可见的图片标签选择，按内容或顺序找到对应的用户来图或画室作品。找不到、指代不明先询问。未指定时读取附图、引用图或本会话中该用户的上一张成图。已自动发图，看完后直接回复。

        Args:
            prompt(string): 明确要改的区域、目标效果和应保留的内容。仅改动用户指定的部分，保持其他主体、构图、风格一致。无需填写图片地址或路径。
            image_number(number): 可选。本轮标签“图片 N”的正整数 N。明确选图时必填，优先于附图。不要照抄历史消息里的旧编号。普通续改时省略。
            start_message(string): 动手改图前直接发给对方的一句简短原话。按当前人设回应修改要求，不超过120字。不写提示词、图片编号，不提前宣称改好，不在正文重复。
        """
        return await self.chat(
            event, prompt, "edit", "tool", image_number, start_message
        )

    async def terminate(self):
        self.closed = True
        tasks = list(self.pending)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.library.db:
            await self.library.db.close()
