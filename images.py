"""OpenAI Images wire format, validation and bounded downloads."""

import asyncio
import base64
import binascii
import io
import ipaddress
import json
import re
import socket
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from PIL import Image, ImageOps


class Problem(Exception):
    """A message safe to display to the operator."""


MAX_FILE = 32 * 1024 * 1024
MAX_INPUTS = 16
MAX_RESPONSE = 128 * 1024 * 1024
TYPES = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}
SENSITIVE = re.compile(
    r"key|authorization|signature|token(?!s)|credential|secret|password|header|cookie|bearer|base64|b64_json|^url$|^data$|edit_state",
    re.IGNORECASE,
)
IDENTITY = (
    "画出参考图中的同一位角色，保持脸型、发型、瞳色、身形比例和标志性细节。"
    "默认沿用原图的服装与画风，按本次要求调整。"
    "根据场景自然安排姿势、表情、光线和构图，避免照搬参考图的站姿和背景。"
)


def field(data, key, limit=128, default=""):
    value = data.get(key, default)
    if not isinstance(value, str) or len(value) > limit or "\0" in value:
        raise Problem(f"{key} 字段无效，长度上限为 {limit}。")
    return value.strip()


def endpoint(raw):
    raw = raw.rstrip("/")
    for suffix in ("/images/generations", "/images/edits"):
        raw = raw.removesuffix(suffix)
    try:
        url = urlsplit(raw)
        if (
            not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
            or "\\" in raw
            or any(c.isspace() for c in raw)
        ):
            raise ValueError
        if url.port is not None and url.port < 1:
            raise ValueError
        if url.scheme != "https" and not (
            url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost", "::1")
        ):
            raise ValueError
    except ValueError:
        raise Problem(
            "请输入 HTTPS 接口根地址（含版本路径），不要在地址中填写密钥、查询参数或账号。"
        ) from None
    return raw


def references(body, mode):
    values = body.get("reference_images")
    if values is None:
        return []
    if not isinstance(values, list):
        raise Problem("参考图请按顺序填写数组。")
    if len(values) + (mode != "text") > MAX_INPUTS:
        raise Problem(f"含人设图或底图在内，每次最多使用 {MAX_INPUTS} 张图片。")
    return values


def parameters(body, provider, mode, identity=IDENTITY):
    prompt = field(body, "prompt", 16000)
    if not prompt:
        raise Problem("请先填写提示词。")
    size = field(body, "size", 12, "1024x1024")
    if size not in ("", "auto") and not re.fullmatch(
        r"[1-9]\d{1,4}x[1-9]\d{1,4}", size
    ):
        raise Problem("尺寸请填宽x高，例如 1024x1536。")
    n = body.get("n", 1)
    if type(n) is not int or not 1 <= n <= 4:
        raise Problem("每次可生成 1–4 张。")
    payload = {
        "model": provider["model"],
        "prompt": f"{identity}\n{prompt}" if mode == "bot" else prompt,
        "n": n,
    }
    if extra_count := len(references(body, mode)):
        count = extra_count + (mode != "text")
        role = {
            "bot": "图1是角色人设，保持角色身份。其余图只提供本次指定的细节。",
            "edit": "图1是待修改的底图，保留未要求修改的部分。其余图只作辅助参考。",
            "text": "按描述分别提取指定特征，创作一幅新画面。",
        }[mode]
        payload["prompt"] = (
            f"共 {count} 张输入图，按上传顺序从图1起编号。{role}\n" + payload["prompt"]
        )
    if size:
        payload["size"] = size
    for key, options in (
        ("quality", ("auto", "high", "medium", "low", "hd", "standard")),
        ("background", ("auto", "opaque", "transparent")),
        ("output_format", ("png", "jpeg", "webp")),
    ):
        value = field(body, key)
        if value and value not in options:
            raise Problem(f"{key} 取值无效。")
        if value:
            payload[key] = value
    extras = body.get("extra", {})
    if (
        not isinstance(extras, dict)
        or len(json.dumps(extras, ensure_ascii=False)) > 8000
    ):
        raise Problem("附加参数应为短 JSON 对象。")
    for key, value in extras.items():
        if (
            not re.fullmatch("[a-zA-Z][a-zA-Z0-9_]{0,63}", key)
            or SENSITIVE.search(key)
            or key.lower()
            in {
                "model",
                "prompt",
                "n",
                "size",
                "image",
                "images",
                "reference_images",
                "image_number",
                "mask",
                "stream",
                "quality",
                "output_format",
                "background",
                "webhook",
                "callback",
                "api_base",
                "base_url",
                "partial_images",
            }
            or not isinstance(value, (str, int, float, bool))
        ):
            raise Problem("附加参数仅支持非敏感的单值字段，不可覆盖标准字段。")
        try:
            json.dumps(value, allow_nan=False)
        except ValueError:
            raise Problem("附加参数含有无效数字。") from None
        payload[key] = value
    return prompt, payload


def inspect_image(raw, directory, uid):
    if not raw or len(raw) > MAX_FILE:
        raise Problem("图片为空或超过 32 MiB。")
    try:
        with Image.open(io.BytesIO(raw), formats=tuple(TYPES)) as image:
            if image.width * image.height > 40_000_000:
                raise Problem("图片超过 4000 万像素。")
            ext = TYPES[image.format]
            size = image.size
            image.thumbnail((512, 512), Image.Resampling.LANCZOS)
            preview = ImageOps.exif_transpose(image).convert("RGBA")
            preview.info.clear()
            buf = io.BytesIO()
            preview.save(buf, "WEBP", quality=84)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise Problem("图片无法解码，请使用有效的 PNG、JPEG 或 WebP。") from None
    for name, contents in (
        (f"{uid}.{ext}", raw),
        (f"{uid}.thumb.webp", buf.getvalue()),
    ):
        path = directory / name
        tmp = path.with_suffix(".part")
        tmp.write_bytes(contents)
        tmp.replace(path)
    return {
        "id": uid,
        "ext": ext,
        "width": size[0],
        "height": size[1],
        "bytes": len(raw),
    }


async def read_limited(res, cap):
    if res.status >= 300:
        hint = {
            400: "请检查模型、尺寸和附加参数",
            401: "请核对 API Key",
            403: "请检查模型访问权限",
            404: "请确认地址与模型支持当前接口",
            413: "图片太大",
            422: "请检查图片格式及参数",
            429: "请检查额度或稍后重试",
        }.get(res.status, "服务暂时不可用")
        raise Problem(f"供应商 HTTP {res.status}，{hint}。")
    data = bytearray()
    async for chunk in res.content.iter_chunked(65536):
        data += chunk
        if len(data) > cap:
            raise Problem("供应商返回内容过大。")
    return bytes(data)


def public_address(address):
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast


class PublicResolver(aiohttp.resolver.ThreadedResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        entries = await super().resolve(host, port, family)
        if not entries or not all(public_address(item["host"]) for item in entries):
            raise Problem("拒绝从内网地址下载远程结果。")
        return entries


async def output_bytes(item):
    if not isinstance(item, dict):
        raise Problem("图片条目格式异常。")
    encoded = item.get("b64_json")
    url = item.get("url", "")
    if isinstance(url, str) and url.startswith("data:image/"):
        encoded = url
    if isinstance(encoded, str) and encoded:
        try:
            return await asyncio.to_thread(
                base64.b64decode, encoded.split(",", 1)[-1], validate=True
            )
        except (ValueError, binascii.Error):
            raise Problem("供应商返回了无效的 Base64 图片。") from None
    if not isinstance(url, str) or not url.startswith("https://"):
        raise Problem("结果里没有 Base64 图片或 HTTPS 下载地址。")
    # Never forward the provider's Authorization header to a CDN.
    try:
        target = aiohttp.client_reqrep.URL(url, encoded=True)
        host = target.raw_host
        if (
            not host
            or target.user is not None
            or "%" in host
            or (aiohttp.helpers.is_ip_address(host) and not public_address(host))
        ):
            raise Problem("图片地址不安全。")
        async with (
            aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(resolver=PublicResolver()),
                timeout=aiohttp.ClientTimeout(total=90),
            ) as client,
            client.get(target, allow_redirects=False) as res,
        ):
            return await read_limited(res, MAX_FILE)
    except (ValueError, aiohttp.ClientError, TimeoutError):
        raise Problem("未能下载供应商返回的图片。") from None


def metadata(value, secret, level=0):
    """Keep generation metadata, excluding credentials, signed URLs and binary fields."""
    if level > 6:
        return None
    if isinstance(value, dict):
        return {
            k: metadata(v, secret, level + 1)
            for k, v in value.items()
            if not SENSITIVE.search(k) and secret not in k
        }
    if isinstance(value, list):
        return [metadata(v, secret, level + 1) for v in value[:100]]
    if isinstance(value, str):
        if len(value) > 32768 or re.search(
            r"https?://|data:image/|Bearer ", value, re.IGNORECASE
        ):
            return "[已省略]"
        return value.replace(secret, "***")
    return value


def multipart(payload, inputs, stack):
    form = aiohttp.FormData()
    for key, value in payload.items():
        form.add_field(key, value if isinstance(value, str) else json.dumps(value))
    for i, reference in enumerate(inputs, 1):
        ext = reference.suffix[1:]
        form.add_field(
            "image" if len(inputs) == 1 else "image[]",
            stack.enter_context(reference.open("rb")),
            filename=f"reference-{i}.{ext}",
            content_type="image/" + ("jpeg" if ext == "jpg" else ext),
        )
    return form


async def generate(provider, payload, inputs: list[Path], timeout):
    headers = {"Authorization": "Bearer " + provider["key"]}
    route = "/images/edits" if inputs else "/images/generations"
    try:
        with ExitStack() as stack:
            args = (
                {"data": multipart(payload, inputs, stack)}
                if inputs
                else {"json": payload}
            )
            async with (
                aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=timeout)
                ) as client,
                client.post(
                    provider["base"] + route,
                    headers=headers,
                    allow_redirects=False,
                    **args,
                ) as res,
            ):
                if len(inputs) > 1 and res.status in (400, 415, 422):
                    raise Problem(
                        f"供应商 HTTP {res.status}，请确认该模型支持多图编辑及 image[] 字段，并检查参数。未自动重试。"
                    )
                data = json.loads(await read_limited(res, MAX_RESPONSE))
                request_id = res.headers.get("x-request-id")
    except (aiohttp.ClientError, TimeoutError):
        raise Problem(
            "供应商连接异常或超时，任务可能已计费，请核实后再提交。"
        ) from None
    except ValueError:
        raise Problem("供应商没有返回有效的 JSON。") from None
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("data"), list)
        or not data["data"]
    ):
        raise Problem("供应商没有返回图片，请检查模型权限、接口和提示词。")
    items = data.pop("data")
    if request_id:
        data["request_id"] = request_id
    return metadata(data, provider["key"]), items
