import logging
import sqlite3
import time

import discord
from discord import app_commands


log = logging.getLogger("discordbot.interactions")
MODULE_FLAGS = {"giveaway": "giveaways_enabled", "ticket": "tickets_enabled",
                "economy": "economy_enabled", "cases": "cases_enabled"}


class UserError(Exception):
    """A message safe to show to a Discord user."""


def migrate(db: sqlite3.Connection, module: str, version: int, sql: str) -> None:
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
            module TEXT NOT NULL, version INTEGER NOT NULL,
            PRIMARY KEY (module, version)
        )""")
    if db.execute("SELECT 1 FROM schema_migrations WHERE module=? AND version=?", (module, version)).fetchone():
        return
    try:
        db.executescript("BEGIN IMMEDIATE;\n" + sql)
        db.execute("INSERT INTO schema_migrations VALUES (?, ?)", (module, version))
        db.commit()
    except BaseException:
        db.rollback()
        raise


def admin(interaction: discord.Interaction) -> bool:
    return interaction.permissions.administrator


def has_role(interaction: discord.Interaction, role_id: int | None) -> bool:
    return bool(role_id and any(role.id == role_id for role in getattr(interaction.user, "roles", ())))


def require_module(interaction: discord.Interaction, module: str):
    if interaction.guild_id is None:
        raise UserError("Ta funkcja działa na serwerze Discord.")
    settings = interaction.client.settings(interaction.guild_id)
    if not settings[MODULE_FLAGS[module]]:
        raise UserError("Ten moduł jest wyłączony na tym serwerze.")
    return settings


async def defer(interaction: discord.Interaction) -> None:
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)


async def reply(interaction: discord.Interaction, content: str | None = None, **kwargs):
    kwargs.pop("ephemeral", None)
    kwargs["allowed_mentions"] = discord.AllowedMentions.none()
    if not interaction.response.is_done():
        return await interaction.response.send_message(content=content, ephemeral=True, **kwargs)
    if interaction.response.type == discord.InteractionResponseType.deferred_channel_message:
        # Webhook files use a different parameter when editing an original reply.
        files = kwargs.pop("files", [])
        single_file = kwargs.pop("file", None)
        if files or single_file:
            kwargs["attachments"] = [*files, *([single_file] if single_file else [])]
        return await interaction.edit_original_response(content=content, **kwargs)
    return await interaction.followup.send(content=content, ephemeral=True, **kwargs)


def log_error(logger, event: str, error: BaseException) -> None:
    status = getattr(error, "status", None)
    code = getattr(error, "code", None)
    logger.warning("%s (%s, status=%s, code=%s)", event, type(error).__name__,
                   status if isinstance(status, int) else "-", code if isinstance(code, int) else "-")


async def report_error(interaction: discord.Interaction, error: BaseException) -> None:
    error = getattr(error, "original", error)
    if isinstance(error, UserError):
        message = str(error)
    elif isinstance(error, (app_commands.MissingPermissions, discord.Forbidden)):
        message = "Discord odmówił dostępu. Sprawdź swoje uprawnienia i uprawnienia bota w tym kanale."
    else:
        log_error(log, "Błąd interakcji", error)
        message = "Nie udało się wykonać tej operacji. Spróbuj ponownie."
    try:
        await reply(interaction, message)
    except discord.HTTPException as reply_error:
        log_error(log, "Nie udało się odpowiedzieć", reply_error)


class RateLimiter:
    def __init__(self, capacity: int = 7, refill_seconds: float = 1.5):
        self.capacity = capacity
        self.refill_seconds = refill_seconds
        self.buckets = {}

    def allow(self, key: tuple[int | None, int], now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if key not in self.buckets and len(self.buckets) >= 10_000:
            self.buckets = {k: bucket for k, bucket in self.buckets.items()
                            if now - bucket[1] < self.capacity * self.refill_seconds}
            if len(self.buckets) >= 10_000:
                return False
        previous, time_stamp = self.buckets.get(key, (self.capacity, now))
        tokens = min(self.capacity, previous + max(0, now - time_stamp) / self.refill_seconds)
        if tokens < 1:
            return False
        self.buckets[key] = (tokens - 1, now)
        return True


async def rate_check(interaction: discord.Interaction) -> bool:
    limiter = getattr(interaction.client, "rate_limiter", None)
    if limiter is None or limiter.allow((interaction.guild_id, interaction.user.id)):
        return True
    await reply(interaction, "Zbyt wiele akcji naraz. Spróbuj ponownie za chwilę.")
    return False


class SafeTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await rate_check(interaction)

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        await report_error(interaction, error)


class SafeView(discord.ui.View):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await rate_check(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        await report_error(interaction, error)


class SafeModal(discord.ui.Modal):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await rate_check(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await report_error(interaction, error)
