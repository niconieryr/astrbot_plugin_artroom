"""Event-local contract with Tavern. Numbers and incoming media never go in settings."""

import base64
import binascii
import re
from dataclasses import dataclass, field

from .images import MAX_FILE, Problem
from .library import Library

SESSION = "astrbot_plugin_artroom:images:v1"
PUBLIC_IMAGE = re.compile(r"P[2-9A-HJ-NP-Z]{7}")
CHAT_MODES = {"draw": "text", "selfie": "bot", "edit": "edit"}


def chat_request(mode, prompt, images=None):
    """Translate the single chat list to the studio's base and auxiliary inputs."""
    if not isinstance(mode, str) or mode not in CHAT_MODES:
        raise Problem("mode 请选择 draw、selfie 或 edit。")
    if images is None:
        images = []
    if not isinstance(images, list) or any(
        not (
            (isinstance(n, str) and PUBLIC_IMAGE.fullmatch(n))
            or (
                (type(n) is int or (isinstance(n, float) and n.is_integer())) and n >= 1
            )
        )
        for n in images
    ):
        raise Problem("images 请原样填写可用的 P 开头图片编号。")
    explicit = mode == "edit" and bool(images)
    return {
        "mode": CHAT_MODES[mode],
        "prompt": prompt,
        "image_number": images[0] if explicit else None,
        "reference_images": images[1:] if explicit else images,
    }


@dataclass(repr=False)
class ImageSession:
    supports_ids = True
    scope: str
    # Populated by Tavern from the exact provider-bound history, never tool arguments.
    targets: dict = field(default_factory=dict)
    delivered: dict = field(default_factory=dict)
    group_context: tuple | None = None
    unified: bool = False

    @classmethod
    def from_event(cls, event, cid):
        context = (event.unified_msg_origin, event.get_self_id(), cid)
        group = event.get_group_id()
        scope = Library.chat_scope(*context, event.get_sender_id(), group)
        return cls(scope, group_context=context if group and scope else None)

    def select(self, number, scope):
        if self.unified:
            if (
                scope
                and scope == self.scope
                and isinstance(number, str)
                and PUBLIC_IMAGE.fullmatch(number)
                and number in self.targets
            ):
                return self.targets[number]
            raise Problem(
                "图片编号不存在或未载入。请按原编号回看，不能用序号或改用其他图片。"
            )
        if isinstance(number, str) and re.fullmatch(r"[1-9][0-9]{0,5}", number):
            number = int(number)
        if isinstance(number, float) and number.is_integer():
            number = int(number)
        if (
            not scope
            or scope != self.scope
            or type(number) is not int
            or number < 1
            or number not in self.targets
        ):
            raise Problem("这个图片编号不在你当前可用的记录中，请确认编号或直接附图。")
        return self.targets[number]

    async def select_many(self, numbers, scope, library):
        """Resolve all numbers, including an explicit base, before saving any inputs."""
        targets = [self.select(n, scope) for n in numbers]
        if len({t["key"] for t in targets}) != len(targets):
            raise Problem("图片编号重复，底图和辅助参考图请各选一次。")
        for target in targets:
            if "upload" not in target:
                # Pre-1.8 outputs are indexed by sender. Only the matched Tavern
                # note supplies that ID. Never accept a scope from a tool argument.
                legacy = None
                if self.group_context and target.get("legacy_sender"):
                    legacy = Library.chat_scope(
                        *self.group_context, target["legacy_sender"]
                    )
                await library.check_output(scope, target["key"], legacy_scope=legacy)
        return targets

    async def previous_group_output(self, scope, library):
        """Before the first shared delivery, resolve the last visible old work."""
        if self.group_context:
            for n in reversed(self.targets):
                if "upload" not in self.targets[n]:
                    (target,) = await self.select_many([n], scope, library)
                    return target["key"]
        return ""


def decode_upload(url):
    """Only allow inline image bytes from host messages. Never resolve links or paths."""
    header, separator, data = url.partition(",")
    if (
        not separator
        or not re.fullmatch(
            r"data:image/(png|jpeg|jpg|webp);base64", header, re.IGNORECASE
        )
        or len(data) > ((MAX_FILE + 2) // 3) * 4
    ):
        raise Problem("历史图片不可用，请重新发送 PNG、JPEG 或 WebP 原图。")
    try:
        return base64.b64decode(data, validate=True)
    except (ValueError, binascii.Error):
        raise Problem("历史图片无法读取，请重新发送原图。") from None
