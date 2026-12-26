"""QQ feedback for an image request. Delivery errors must not abort the drawing."""

import asyncio
import logging
import time

log = logging.getLogger(__name__)

# Keep clear of the reservation markers used by video parsers.
FACES = {"start": "30", "success": "76", "failure": "67"}


async def announce(event, text):
    """Send one plain message to the triggering chat before waiting for a slot."""
    if not isinstance(text, str) or not text.strip():
        return None
    text = " ".join(text.split())
    if len(text) > 120 or "\0" in text:
        return None
    try:
        platform = event.get_platform_name().lower()
        if not any(p in platform for p in ("aiocqhttp", "onebot", "qqofficial")):
            return None
        async with asyncio.timeout(5):
            await event.send(event.plain_result(text))
    except Exception as exc:  # noqa: BLE001 - adapter errors may contain private data
        log.warning("ArtRoom start message failed (%s)", type(exc).__name__)
        sent = False
    else:
        sent = True
    return {"text": text, "time": time.time(), "sent": sent}


async def react(event, config, phase):
    """Attach a status to the triggering message. Never send a text fallback."""
    if not config.get("reactions", True):
        return
    try:
        platform = event.get_platform_name().lower()
        if "aiocqhttp" not in platform and "onebot" not in platform:
            return
        message_id = getattr(event.message_obj, "message_id", None)
        face = str(config.get("emoji_" + phase, FACES[phase])).strip()
        if not message_id or not face.isascii() or not face.isdecimal():
            return
        async with asyncio.timeout(2):
            await event.bot.call_action(
                "set_msg_emoji_like",
                message_id=int(message_id),
                emoji_id=face,
                emoji_type="1",
                set=True,
            )
    except Exception as exc:  # noqa: BLE001 - an adapter failure must not abort the task
        log.warning("ArtRoom reaction %s failed (%s)", phase, type(exc).__name__)
