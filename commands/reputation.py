"""Administrator-issued plus/minus entries on a channel reserved for bot posts."""
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import logging
from weakref import WeakValueDictionary

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.common import UserError, admin, defer, log_error, reply
from utils.style import ACCENT, SUCCESS, DANGER, card
from .reputation_store import ReputationStore


log = logging.getLogger("discordbot.reputation")
NO_MENTIONS = discord.AllowedMentions.none()
NETWORK_ERRORS = (discord.HTTPException, OSError, TimeoutError, aiohttp.ClientError)
WRITE_FLAGS = ("send_messages", "send_messages_in_threads", "create_public_threads", "create_private_threads", "manage_webhooks")
BOT_FLAGS = {"view_channel": True, "send_messages": True, "embed_links": True, "read_message_history": True}
NETWORK_TIMEOUT = 8
ROLE_OUTCOMES = {"warn": "⚠️ Ostrzeżenie", "minus": "➖ Minus", "degrade": "⬇️ Degradacja",
                 "plus": "➕ Plus", "minus_removed": "✅ Plus usunął jeden minus", "promote": "⬆️ Awans"}


def role_note(post):
    if not post.get("role_result"):
        return "⏳ Rangi oczekują na konfigurację lub ponowienie." if post.get("role_sync_state") == "pending" else ""
    result = json.loads(post["role_result"])
    label = ROLE_OUTCOMES.get(result.get("outcome"), "Postęp zapisany")
    if result.get("role_status") == "boundary":
        text = "🏁 Osiągnięto granicę drabinki; ranga pozostaje bez zmiany."
    elif result.get("role_status") == "skipped":
        text = label + " · automatyczna zmiana rang pominięta."
    else:
        text = label + (" · rangi zaktualizowane" if result.get("role_applied") else " · zmiana rangi oczekuje na realizację")
    state = result.get("state", {})
    if all(key in state for key in ("warns", "minuses", "pluses")):
        text += f"\nPo tej ocenie: warny **{state['warns']}/3** · minusy **{state['minuses']}/3** · plusy **{state['pluses']}/3**."
    return text


def escape(value, maximum):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(value)[:maximum]))


def administrator(target):
    permissions = target.permissions if isinstance(target, discord.Role) else getattr(target, "guild_permissions", None)
    return bool(permissions and permissions.administrator)


def readonly_overwrites(channel):
    """Change only posting permissions and the bot's own minimum access."""
    guild = channel.guild
    me = guild.me
    if me is None:
        raise UserError("Nie udało się sprawdzić członkostwa bota na serwerze.")
    result = {target: discord.PermissionOverwrite.from_pair(*overwrite.pair()) for target, overwrite in channel.overwrites.items()}
    result.setdefault(guild.default_role, discord.PermissionOverwrite())
    for target, overwrite in result.items():
        if target.id == me.id or administrator(target):
            continue
        overwrite.update(**{flag: False for flag in WRITE_FLAGS})
    result.setdefault(me, discord.PermissionOverwrite()).update(**BOT_FLAGS)
    if len(result) > 100:
        raise UserError("Kanał ma zbyt wiele indywidualnych reguł uprawnień. Usuń zbędne reguły i spróbuj ponownie.")
    return result


def overwrite_signature(overwrites):
    return sorted((target.id, isinstance(target, discord.Role), allow.value, deny.value)
                  for target, overwrite in overwrites.items() for allow, deny in [overwrite.pair()])


def validate_channel(guild, channel):
    if not isinstance(channel, discord.TextChannel) or channel.type != discord.ChannelType.text or channel.guild.id != guild.id:
        raise UserError("Wybierz zwykły kanał tekstowy na tym serwerze.")
    if guild.me is None:
        raise UserError("Nie udało się sprawdzić uprawnień bota.")
    permissions = channel.permissions_for(guild.me)
    required = {"view_channel": "Wyświetlanie kanału", "send_messages": "Wysyłanie wiadomości",
                "embed_links": "Osadzanie linków", "read_message_history": "Czytanie historii wiadomości",
                "manage_roles": "Zarządzanie uprawnieniami", "manage_channels": "Zarządzanie kanałami"}
    missing = [label for key, label in required.items() if not getattr(permissions, key)]
    if missing:
        raise UserError("Na kanale ocen bot potrzebuje uprawnień: " + ", ".join(missing) + ".")
    return channel


async def ensure_readonly(guild, channel):
    validate_channel(guild, channel)
    desired = readonly_overwrites(channel)
    if overwrite_signature(channel.overwrites) != overwrite_signature(desired):
        async with asyncio.timeout(NETWORK_TIMEOUT):
            updated = await channel.edit(overwrites=desired, reason="Kanał plusów i minusów: publikacja przez bota")
        channel = updated or channel
    return channel


def post_embed(post):
    positive = post["delta"] > 0
    embed = card("Oceny", title="➕ Przyznano plusa" if positive else "➖ Przyznano minusa",
                          description=f"**{escape(post['target_name'], 100)}** · <@{post['user_id']}>",
                          colour=SUCCESS if positive else DANGER,
                          timestamp=datetime.fromtimestamp(post["created_at"], tz=timezone.utc))
    embed.add_field(name="📝 Powód", value=escape(post["reason"], 500), inline=False)
    embed.add_field(name="🛡️ Administrator", value=f"{escape(post['actor_name'], 100)} · <@{post['actor_id']}>", inline=False)
    balance = post["plus_total"] - post["minus_total"]
    embed.add_field(name="➕ Plusy w historii", value=str(post["plus_total"]))
    embed.add_field(name="➖ Minusy w historii", value=str(post["minus_total"]))
    embed.add_field(name="📊 Bilans historii", value=f"{balance:+d}")
    note = role_note(post)
    if note:
        embed.add_field(name="🏷️ Rangi i aktywny postęp", value=note, inline=False)
    embed.set_footer(text=f"Ocena #{post['id']} • reputation:{post['guild_id']}:{post['id']}")
    return embed


class Reputation(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.store = ReputationStore(bot.db)
        self.locks = WeakValueDictionary()
        self.active = set()
        self.closing = False

    def lock(self, guild_id):
        return self.locks.setdefault(guild_id, asyncio.Lock())

    async def cog_load(self):
        self.recover.start()

    async def cog_unload(self):
        self.closing = True
        worker = self.recover.get_task()
        self.recover.cancel()
        if worker:
            await asyncio.gather(worker, return_exceptions=True)
        running = [task for task in self.active if task is not asyncio.current_task()]
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)

    def ensure_open(self):
        if self.closing:
            raise UserError("System ocen jest wyłączany. Spróbuj ponownie za chwilę.")

    async def find_channel(self, guild, channel_id):
        channel = guild.get_channel(channel_id)
        if channel is None:
            async with asyncio.timeout(NETWORK_TIMEOUT):
                channel = await guild.fetch_channel(channel_id)
        return channel

    async def sync_roles(self, post):
        if post.get("role_sync_state") != "pending":
            return post
        get_cog = getattr(self.bot, "get_cog", None)
        engine = get_cog("Discipline") if get_cog else None
        guild = self.bot.get_guild(post["guild_id"])
        if engine is None or guild is None or not engine.store.settings(post["guild_id"])["enabled"]:
            return post
        try:
            result = await engine.record(guild, post["user_id"], f"rep:{post['id']}",
                                        "plus" if post["delta"] > 0 else "minus", post["reason"], post["actor_id"])
            self.store.roles_recorded(post["guild_id"], post["id"], result)
        except (UserError, *NETWORK_ERRORS) as error:
            self.store.role_failed(post["guild_id"], post["id"], error)
            log_error(log, "Ocena zapisana, naliczenie rangi oczekuje na ponowienie", error)
        return self.store.get(post["guild_id"], post["id"])

    async def publish(self, post):
        self.ensure_open()
        task = asyncio.current_task()
        self.active.add(task)
        try:
            async with self.lock(post["guild_id"]):
                self.ensure_open()
                post = self.store.get(post["guild_id"], post["id"])
                post = await self.sync_roles(post)
                if post["message_id"]:
                    return True
                settings = self.store.settings(post["guild_id"])
                if not settings["enabled"]:
                    return False
                if self.store.oldest_pending(post["guild_id"]) != post["id"]:
                    return False
                guild = self.bot.get_guild(post["guild_id"])
                if guild is None:
                    return False
                attempted = False
                try:
                    channel = await self.find_channel(guild, post["channel_id"])
                    channel = await ensure_readonly(guild, channel)
                    marker = f"reputation:{post['guild_id']}:{post['id']}"
                    history = []
                    async with asyncio.timeout(NETWORK_TIMEOUT):
                        async for message in channel.history(limit=50):
                            history.append(message)
                            if message.author.id == self.bot.user.id and any((embed.footer.text or "").endswith(marker) for embed in message.embeds):
                                self.store.published(post["guild_id"], post["id"], message.id)
                                return True
                    if post["attempts"] and len(history) == 50:
                        oldest = getattr(history[-1], "created_at", None)
                        if oldest is not None and oldest.timestamp() > post["created_at"]:
                            # Do not risk resending beyond the verified search window.
                            self.store.attempted(post["guild_id"], post["id"])
                            attempted = True
                            self.store.failed(post["guild_id"], post["id"], "UncertainDelivery")
                            log.warning("reputation.delivery.uncertain guild=%s post=%s", post["guild_id"], post["id"])
                            return False
                    post = self.store.attempted(post["guild_id"], post["id"])
                    attempted = True
                    nonce = hashlib.blake2b(f"reputation:{post['guild_id']}:{post['id']}".encode(), digest_size=12).hexdigest()
                    async with asyncio.timeout(NETWORK_TIMEOUT):
                        message = await channel.send(embed=post_embed(post), allowed_mentions=NO_MENTIONS, nonce=nonce)
                    self.store.published(post["guild_id"], post["id"], message.id)
                    return True
                except discord.NotFound as error:
                    self.store.disable_channel(post["guild_id"], post["channel_id"])
                    self.store.attempted(post["guild_id"], post["id"])
                    self.store.failed(post["guild_id"], post["id"], type(error).__name__)
                    log_error(log, "Kanał ocen jest niedostępny; wyłączono publikowanie", error)
                except (UserError, *NETWORK_ERRORS) as error:
                    # At least one attempt is counted even when failure happened before send.
                    if not attempted:
                        self.store.attempted(post["guild_id"], post["id"])
                    self.store.failed(post["guild_id"], post["id"], type(error).__name__)
                    log_error(log, "Nie udało się opublikować oceny; wpis pozostaje w kolejce", error)
                return False
        finally:
            self.active.discard(task)

    @tasks.loop(seconds=60)
    async def recover(self):
        if self.closing:
            return
        get_cog = getattr(self.bot, "get_cog", None)
        engine = get_cog("Discipline") if get_cog else None
        for guild in getattr(self.bot, "guilds", ()):
            if engine is None or not engine.store.settings(guild.id)["enabled"]:
                continue
            for post in self.store.role_pending(guild.id):
                try:
                    await self.sync_roles(post)
                except Exception as error:
                    log_error(log, "Nie udało się wznowić naliczania rang za oceny", error)
        for post in self.store.pending():
            try:
                await self.publish(post)
            except Exception as error:
                log_error(log, "Błąd odzyskiwania kolejki ocen", error)

    @recover.before_loop
    async def before_recover(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        if not self.closing:
            self.store.disable_channel(channel.guild.id, channel.id)

    def status_embed(self, guild_id, *, changed=False):
        settings = self.store.settings(guild_id)
        queue = self.store.queue_counts(guild_id)
        embed = card("Oceny", title="✅ Zapisano system ocen" if changed else "➕➖ Plusy i minusy", colour=ACCENT)
        embed.add_field(name="Stan", value="🟢 Włączony" if settings["enabled"] else "⚪ Wyłączony")
        embed.add_field(name="Kanał", value=f"<#{settings['channel_id']}>" if settings["channel_id"] else "Wybierz w opcji `kanal`.")
        embed.add_field(name="Publikowanie", value="Wiadomości publikuje bot. Członkowie mogą czytać; pisanie i tworzenie wątków są wyłączone.", inline=False)
        if queue["pending"]:
            embed.add_field(name="⏳ Zapisane, niewysłane", value=f"{queue['pending']} wpisów · wstrzymane po błędach {queue['paused']}. "
                            "Po poprawieniu uprawnień uruchom ponownie `/config oceny wlaczone:true`.", inline=False)
        embed.set_footer(text="Oceny dodaje administracja przez /ocena • Administrator zachowuje uprawnienia Discorda")
        return embed

    @app_commands.command(name="oceny", description="Ustaw kanał tylko do publikowania plusów i minusów przez bota")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    async def configure(self, interaction: discord.Interaction, kanal: discord.TextChannel | None = None,
                        wlaczone: bool | None = None):
        if not admin(interaction):
            raise UserError("System ocen konfiguruje administrator serwera.")
        self.ensure_open()
        await defer(interaction)
        self.ensure_open()
        if kanal is None and wlaczone is None:
            return await reply(interaction, embed=self.status_embed(interaction.guild_id))
        task = asyncio.current_task()
        self.active.add(task)
        try:
            async with self.lock(interaction.guild_id):
                self.ensure_open()
                previous = self.store.settings(interaction.guild_id)
                enabled = wlaczone if wlaczone is not None else (True if kanal is not None else previous["enabled"])
                channel_id = kanal.id if kanal is not None else previous["channel_id"]
                if enabled or kanal is not None:
                    if channel_id is None:
                        raise UserError("Najpierw wybierz kanał w opcji `kanal`.")
                    channel = kanal or await self.find_channel(interaction.guild, channel_id)
                    await ensure_readonly(interaction.guild, channel)
                self.store.configure(interaction.guild_id, channel_id, enabled)
            await reply(interaction, embed=self.status_embed(interaction.guild_id, changed=True))
        finally:
            self.active.discard(task)

    @app_commands.command(name="ocena", description="Przyznaj graczowi plusa lub minusa z uzasadnieniem")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.choices(typ=[app_commands.Choice(name="➕ Plus", value="plus"), app_commands.Choice(name="➖ Minus", value="minus")])
    async def add(self, interaction: discord.Interaction, gracz: discord.Member, typ: app_commands.Choice[str],
                  powod: app_commands.Range[str, 1, 500]):
        if not admin(interaction):
            raise UserError("Plusy i minusy może przyznawać administrator serwera.")
        if gracz.guild.id != interaction.guild_id or typ.value not in {"plus", "minus"}:
            raise UserError("Wybierz członka tego serwera oraz rodzaj oceny.")
        self.ensure_open()
        await defer(interaction)
        self.ensure_open()
        post = self.store.reserve(interaction.guild_id, str(interaction.id), gracz.id, interaction.user.id,
                                  1 if typ.value == "plus" else -1, powod, gracz.display_name, interaction.user.display_name)
        await reply(interaction, f"📝 Ocena **#{post['id']}** została zapisana. Publikuję ją na kanale ocen…")
        sent = await self.publish(post)
        post = self.store.get(post["guild_id"], post["id"])
        title = f"✅ Ocena #{post['id']} opublikowana" if sent else f"⏳ Ocena #{post['id']} w kolejce"
        embed = card("Oceny", title=title, colour=SUCCESS if sent else ACCENT,
                              description=f"Ocena gracza <@{post['user_id']}> została zapisana.")
        embed.add_field(name="📊 Bilans historii", value=f"**{post['plus_total'] - post['minus_total']:+d}**")
        if note := role_note(post):
            embed.add_field(name="🏷️ Postęp rang", value=note, inline=False)
        view = None
        if sent and post["message_id"]:
            view = discord.ui.View()
            url = f"https://discord.com/channels/{post['guild_id']}/{post['channel_id']}/{post['message_id']}"
            view.add_item(discord.ui.Button(label="Otwórz opublikowaną ocenę", url=url))
        elif not sent:
            embed.add_field(name="Publikacja", value="Sprawdź kanał i uprawnienia przez `/config oceny`.", inline=False)
        await reply(interaction, embed=embed, view=view)


async def setup(bot):
    await bot.add_cog(Reputation(bot))
