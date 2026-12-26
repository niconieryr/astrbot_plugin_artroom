"""Native QQ message reactions, isolated from image generation and delivery."""

import asyncio
import logging

log = logging.getLogger(__name__)

# Keep clear of the reservation markers used by video parsers.
FACES = {"start": "30", "success": "76", "failure": "67"}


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
