"""Shared presentation and pacing for Discord game animations."""
import asyncio
from itertools import islice
import logging
import math

import aiohttp
import discord

from utils.style import ACCENT, SECTIONS, label_card

log = logging.getLogger("discordbot.game.animation")
MIN_FRAME_DELAY = 0.8
MAX_FRAME_DELAY = 3.0
MAX_FRAMES = 64
FRAME_EDIT_TIMEOUT = 8
NETWORK_ERRORS = (discord.HTTPException, OSError, TimeoutError, aiohttp.ClientError)


def progress_bar(current: int, total: int, *, width: int = 8) -> str:
    filled = min(width, max(0, current * width // total)) if total > 0 else 0
    return "▰" * filled + "▱" * (width - filled)


class AnimationFrame(discord.Embed):
    """An ordinary Discord embed with local-only presentation timing."""
    __slots__ = ("duration",)

    def __init__(self, *, duration=MIN_FRAME_DELAY, section=None, **kwargs):
        if section is not None and kwargs.get("colour") in (None, ACCENT):
            kwargs["colour"] = SECTIONS[section]
        super().__init__(**kwargs)
        if section is not None:
            label_card(self, section)
        self.duration = duration

    @classmethod
    def from_embed(cls, embed, *, duration=MIN_FRAME_DELAY):
        frame = cls.from_dict(embed.to_dict())
        frame.duration = duration
        return frame


def frame_delay(frame, fallback=MIN_FRAME_DELAY):
    try:
        interval = float(getattr(frame, "duration", fallback))
    except (TypeError, ValueError, OverflowError):
        interval = MIN_FRAME_DELAY
    if not math.isfinite(interval):
        interval = MIN_FRAME_DELAY
    return max(MIN_FRAME_DELAY, min(MAX_FRAME_DELAY, interval))


def animation_duration(frames, *, delay=MIN_FRAME_DELAY):
    return sum(frame_delay(frame, delay) for frame in islice(frames, MAX_FRAMES))


async def animate_frames(edit, frames, *, delay=MIN_FRAME_DELAY, first_frame_shown=False):
    """Show cosmetic frames; the caller always owns final-result publication.

    The final transient frame also gets a pause so a result is not instantly
    overwritten. Cancellation is deliberately propagated to the owning cog.
    An already published first frame and unchanged consecutive frames keep
    their display time without another Discord edit.
    """
    displayed = None
    for index, frame in enumerate(islice(frames, MAX_FRAMES)):
        payload = frame.to_dict()
        if payload != displayed and not (index == 0 and first_frame_shown):
            try:
                async with asyncio.timeout(FRAME_EDIT_TIMEOUT):
                    await edit(embed=frame, view=None, allowed_mentions=discord.AllowedMentions.none())
            except NETWORK_ERRORS as error:
                # HTTP errors can carry webhook URLs. Never copy their text to logs.
                log.warning("animation.frame.failed type=%s", type(error).__name__)
                return False
        displayed = payload
        await asyncio.sleep(frame_delay(frame, delay))
    return True
