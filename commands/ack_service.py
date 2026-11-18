"""Reaction confirmation with persistent 24h/2h windows and no cached-only penalties."""
import asyncio
import hashlib
import json
import logging
import re
import time
from weakref import WeakValueDictionary

import aiohttp
import discord
from discord.ext import commands, tasks

from utils.common import SafeView, UserError, admin, defer, log_error, reply
from utils.style import ACCENT, WARNING, card
from .ack_store import AckStore, GRACE_SECONDS


LOG = logging.getLogger("discordbot.acknowledgements")
NETWORK_ERRORS = (discord.HTTPException, TimeoutError, OSError, aiohttp.ClientError)
LINK = re.compile(r"https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/channels/([0-9]{1,20})/([0-9]{1,20})/([0-9]{1,20})/?$")
CAMPAIGN_STATES = {"read": "🟢 Oczekiwanie na reakcje", "grace": "🟡 Przypomnienia i dodatkowy czas",
                   "finished": "✅ Zakończone", "cancelled": "⚪ Anulowane"}


def emoji_key(emoji):
    parsed = discord.PartialEmoji.from_str(str(emoji))
    return f"id:{parsed.id}" if parsed.id else f"unicode:{parsed.name}"


class CampaignBrowser(SafeView):
    def __init__(self, cog, interaction, page, pages):
        super().__init__(timeout=180)
        self.cog, self.page = cog, page
        self.guild_id, self.user_id = interaction.guild_id, interaction.user.id
        self.previous.disabled = page <= 1
        self.next.disabled = page >= pages

    async def update(self, interaction, page):
        if interaction.guild_id != self.guild_id or interaction.user.id != self.user_id or not admin(interaction):
            raise UserError("Otwórz własną listę potwierdzeń przez /odczyt lista.")
        embed, view = self.cog.campaign_page(interaction, page)
        await interaction.response.edit_message(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        self.stop()

    @discord.ui.button(label="Wstecz", emoji="◀️")
    async def previous(self, interaction, button):
        await self.update(interaction, self.page - 1)

    @discord.ui.button(label="Odśwież", emoji="🔄")
    async def refresh(self, interaction, button):
        await self.update(interaction, self.page)

    @discord.ui.button(label="Dalej", emoji="▶️")
    async def next(self, interaction, button):
        await self.update(interaction, self.page + 1)


class Acknowledgements(commands.Cog):
    def __init__(self, bot):
        self.bot, self.store = bot, AckStore(bot.db)
        self.locks = WeakValueDictionary()
        self.jobs, self.closing = set(), False

    @staticmethod
    def now():
        return int(time.time())

    def lock(self, campaign_id):
        return self.locks.setdefault(campaign_id, asyncio.Lock())

    def ensure_open(self):
        if self.closing:
            raise UserError("Sprawdzanie odczytów jest wyłączane. Spróbuj za chwilę.")

    def discipline(self, guild):
        cog = self.bot.get_cog("Discipline")
        if cog is None or not cog.store.settings(guild.id).get("enabled"):
            raise UserError("Najpierw skonfiguruj i włącz rangi ostrzeżeń, plusów, minusów oraz drabinkę w panelu rang.")
        cog.validate_configuration(guild)
        return cog

    @staticmethod
    def manageable(guild, member):
        return (not member.bot and member.id != guild.owner_id and guild.me is not None
                and member.top_role < guild.me.top_role)

    @staticmethod
    def sees(channel, member):
        permissions = channel.permissions_for(member)
        return permissions.view_channel and permissions.read_message_history

    async def channel(self, guild, channel_id):
        channel = guild.get_channel(channel_id)
        if channel is None:
            async with asyncio.timeout(8):
                channel = await guild.fetch_channel(channel_id)
        if not isinstance(channel, discord.TextChannel) or channel.type not in {discord.ChannelType.text, discord.ChannelType.news}:
            raise UserError("Wybierz wiadomość na kanale tekstowym lub ogłoszeniowym. Wątki i fora nie są obsługiwane w sprawdzaniu odczytów.")
        return channel

    async def source(self, guild, campaign):
        channel = await self.channel(guild, campaign["channel_id"])
        if guild.me is None or not self.sees(channel, guild.me):
            raise UserError("Bot utracił dostęp do ogłoszenia. Sprawdzanie kar jest wstrzymane.")
        async with asyncio.timeout(8):
            message = await channel.fetch_message(campaign["message_id"])
        return channel, message

    async def scan(self, message, campaign):
        users = set()
        async with asyncio.timeout(120):
            for reaction in message.reactions:
                if emoji_key(reaction.emoji) == campaign["emoji_key"]:
                    for kind in (discord.ReactionType.normal, discord.ReactionType.burst):
                        async for user in reaction.users(limit=None, type=kind):
                            users.add(user.id)
        self.store.acknowledge(campaign["id"], users, now=self.now(), from_scan=True)

    async def eligible_member(self, guild, channel, campaign, user_id):
        try:
            async with asyncio.timeout(8):
                member = await guild.fetch_member(user_id)
        except discord.NotFound:
            self.store.skip(campaign["id"], user_id)
            return None
        if not self.manageable(guild, member) or not self.sees(channel, member):
            self.store.skip(campaign["id"], user_id)
            return None
        if campaign["role_id"] is not None and not any(role.id == campaign["role_id"] for role in member.roles):
            self.store.skip(campaign["id"], user_id)
            return None
        return member

    async def refresh_audience(self, guild, channel, campaign):
        pending = {row["user_id"] for row in self.store.members(campaign["id"], "pending")}
        eligible = set()
        # Apply skipped states only after the entire listing succeeds.
        async with asyncio.timeout(120):
            async for member in guild.fetch_members(limit=None):
                if member.id in pending and self.manageable(guild, member) and self.sees(channel, member):
                    if campaign["role_id"] is None or any(role.id == campaign["role_id"] for role in member.roles):
                        eligible.add(member.id)
        for user_id in pending - eligible:
            self.store.skip(campaign["id"], user_id)

    async def start(self, interaction, message_link, report_channel, role=None, emoji="✅"):
        if not admin(interaction):
            raise UserError("Sprawdzanie ogłoszeń uruchamia administrator.")
        self.ensure_open()
        await defer(interaction)
        task = asyncio.current_task()
        self.jobs.add(task)
        try:
            return await self._create(interaction, message_link, report_channel, role, emoji)
        finally:
            self.jobs.discard(task)

    async def _create(self, interaction, message_link, report_channel, role, emoji):
        guild = interaction.guild
        self.discipline(guild)
        if not self.bot.intents.members:
            raise UserError("Włącz Server Members Intent w Discord Developer Portal i DISCORD_MEMBERS_INTENT=true w .env, a potem zrestartuj bota. Potrzebna jest pełna lista odbiorców.")
        match = LINK.fullmatch(str(message_link).strip())
        if not match or int(match[1]) != guild.id:
            raise UserError("Wklej link do wiadomości na tym serwerze: https://discord.com/channels/serwer/kanał/wiadomość.")
        if ongoing := self.store.by_message(guild.id, int(match[3])):
            raise UserError(f"Ta wiadomość ma już aktywne sprawdzenie **#{ongoing['id']}**. Zobacz je w `/odczyt lista`.")
        if not isinstance(emoji, str) or not emoji.strip() or len(emoji) > 128:
            raise UserError("Wybierz jedną reakcję, np. ✅.")
        emoji = emoji.strip()
        if not isinstance(report_channel, discord.TextChannel) or report_channel.guild.id != guild.id or report_channel.type not in {discord.ChannelType.text, discord.ChannelType.news}:
            raise UserError("Wybierz tekstowy lub ogłoszeniowy kanał raportów na tym serwerze.")
        report_permissions = report_channel.permissions_for(guild.me)
        if not all(getattr(report_permissions, key) for key in ("view_channel", "send_messages", "embed_links", "read_message_history")):
            raise UserError("Na kanale raportów bot potrzebuje widoczności, wysyłania wiadomości, embedów i historii.")
        if role is not None and (role.guild.id != guild.id or role.is_default()):
            raise UserError("Wybierz rolę odbiorców z tego serwera, inną niż @everyone, albo pomiń to pole dla wszystkich uprawnionych członków.")
        channel = await self.channel(guild, int(match[2]))
        permissions = channel.permissions_for(guild.me)
        if not self.sees(channel, guild.me) or not permissions.add_reactions:
            raise UserError("Przy ogłoszeniu bot potrzebuje widoczności, historii i dodawania reakcji.")
        async with asyncio.timeout(8):
            message = await channel.fetch_message(int(match[3]))
        audience = []
        async with asyncio.timeout(120):
            async for member in guild.fetch_members(limit=None):
                if (self.manageable(guild, member) and self.sees(channel, member)
                        and (role is None or any(current.id == role.id for current in member.roles))):
                    audience.append(member.id)
        if not audience:
            raise UserError("Brak odbiorców, którym bot może nadać rangi i którzy mają dostęp do ogłoszenia.")
        async with asyncio.timeout(8):
            await message.add_reaction(emoji)
        self.ensure_open()
        campaign = self.store.create(guild.id, interaction.user.id, channel.id, message.id, report_channel.id,
                                     emoji, emoji_key(emoji), role.id if role else None, audience, now=self.now())
        try:
            await self.scan(message, campaign)
        except NETWORK_ERRORS as error:
            self.store.error(campaign["id"], type(error).__name__, now=self.now())
        await reply(interaction, embed=card("Ogłoszenia", title=f"📣 Sprawdzanie odczytu #{campaign['id']}", colour=ACCENT,
            description=f"[Ogłoszenie]({self.store.link(campaign)}) · reakcja **{emoji}**\n"
                        f"Odbiorcy · **{len(audience)}**\nTermin · <t:{campaign['read_deadline']}:f>\n"
                        f"Raporty · <#{report_channel.id}>\n\nPo 24 godzinach: oznaczenie osób bez reakcji i przypomnienie PV. "
                        "Potem każda osoba ma jeszcze 2 godziny od próby dostarczenia przypomnienia. "
                        "Po terminie naliczane jest ostrzeżenie.\n\n"
                        "Lista odbiorców jest zapisana teraz. Boty, właściciel i osoby z rangą nie niższą od bota są pomijane."))
        return campaign

    async def show(self, interaction, page=1):
        if not admin(interaction):
            raise UserError("Listę sprawdzeń odczytu widzi administrator.")
        await defer(interaction)
        embed, view = self.campaign_page(interaction, page)
        await reply(interaction, embed=embed, view=view)

    def campaign_page(self, interaction, page):
        rows, page, pages = self.store.recent(interaction.guild_id, page)
        embed = card("Ogłoszenia", title="📣 Potwierdzenia odczytania", colour=ACCENT,
                              description=f"Strona **{page}/{pages}** · aktywne sprawdzenia na początku.")
        for campaign in rows:
            counts = self.store.counts(campaign["id"])
            state_key = campaign["phase"] if campaign["status"] == "active" else campaign["status"]
            total = sum(count for status, count in counts.items() if status != "skipped")
            value = (f"**{CAMPAIGN_STATES.get(state_key, 'Sprawdzanie')}** · [Ogłoszenie]({self.store.link(campaign)})\n"
                     f"✅ Potwierdzone **{counts.get('ack', 0)}/{total}** · ⏳ Oczekujące {counts.get('pending', 0)}\n"
                     f"🔔 Przypomnienia {counts.get('reminded', 0)} · ⚠️ Konsekwencje {counts.get('punished', 0)}")
            if state_key == "read":
                value += f"\nTermin <t:{campaign['read_deadline']}:R> · reakcja {campaign['emoji']}"
            if campaign["last_error"]:
                value += f"\n⚠️ {discord.utils.escape_markdown(campaign['last_error'])}"
            embed.add_field(name=f"Sprawdzenie #{campaign['id']}", value=value, inline=False)
        if not embed.fields:
            embed.description = "Brak zapisanych sprawdzeń odczytania."
        return embed, CampaignBrowser(self, interaction, page, pages) if rows else None

    def reconcile_events(self, campaign):
        # Engine counters commit before Discord role I/O. Restore the report if
        # the process stopped between that commit and our participant update.
        discipline = self.bot.get_cog("Discipline")
        lookup = getattr(getattr(discipline, "store", None), "event", None)
        if lookup is not None:
            for member in self.store.members(campaign["id"]):
                if (member["status"] != "punished" and member["grace_deadline"] is not None
                        and member["grace_deadline"] <= self.now()):
                    result = lookup(campaign["guild_id"], f"ack:{campaign['id']}:{member['user_id']}")
                    if result is not None:
                        self.store.punished(campaign, member["user_id"], result, now=self.now())

    def cancel_campaign(self, guild_id, campaign_id, reason="Anulowano przez administratora"):
        self.store.cancel(guild_id, campaign_id, reason)
        self.reconcile_events(self.store.get(guild_id, campaign_id))

    async def cancel(self, interaction, campaign_id):
        if not admin(interaction):
            raise UserError("Sprawdzanie odczytu anuluje administrator.")
        await defer(interaction)
        # Persist cancellation immediately even when a campaign is awaiting a
        # network request. The discipline guard rechecks this before recording.
        self.cancel_campaign(interaction.guild_id, campaign_id)
        await reply(interaction, f"✅ Sprawdzanie **#{campaign_id}** anulowane. Pozostałe osoby nie dostaną kar z tego sprawdzenia.")

    async def check_now(self, interaction, campaign_id):
        if not admin(interaction):
            raise UserError("Sprawdzanie odczytu uruchamia administrator.")
        await defer(interaction)
        campaign = self.store.get(interaction.guild_id, campaign_id)
        await self.process(campaign, early=True)
        updated = self.store.get(interaction.guild_id, campaign_id)
        if updated["status"] == "finished":
            notice = "Sprawdzanie zakończone. Nie ma już osób oczekujących na reakcję."
        elif updated["status"] == "cancelled":
            notice = "Sprawdzanie zostało anulowane. Szczegóły znajdziesz w `/odczyt lista`."
        elif updated["phase"] == "read" or updated["last_error"]:
            notice = ("Termin skrócony. Bot nie dokończył sprawdzania w tej próbie. "
                      "Stan znajdziesz w `/odczyt lista`. Każdy nadal ma 2 godziny od próby wysłania przypomnienia.")
        else:
            notice = "Uruchomiono przypomnienia. Każdy bez reakcji ma **2 godziny** od próby wysłania przypomnienia na PV."
        await reply(interaction, f"📣 **Odczyt #{campaign_id}** · {notice}")

    async def publish_reports(self, guild, campaign):
        reports = self.store.reports(campaign["id"], now=self.now())
        if self.store.get(campaign["guild_id"], campaign["id"])["status"] == "cancelled":
            reports = [report for report in reports if ":penalty:" in report["report_key"]]
        if not reports:
            return
        channel = await self.channel(guild, campaign["report_channel_id"])
        for report in reports:
            marker = report["report_key"]
            try:
                if report["attempts"] and report["last_error"] not in {"Forbidden", "NotFound"}:
                    history = []
                    async with asyncio.timeout(12):
                        async for message in channel.history(limit=100):
                            history.append(message)
                            if message.author.id == self.bot.user.id and any((embed.footer.text or "") == marker for embed in message.embeds):
                                self.store.report_sent(report["id"], message.id)
                                break
                        else:
                            if len(history) == 100 and history[-1].created_at.timestamp() > report["created_at"]:
                                self.store.report_failed(report["id"], "UncertainDelivery", now=self.now())
                                self.store.error(campaign["id"], "Nie można bezpiecznie potwierdzić dostarczenia raportu. Anuluj sprawdzenie lub sprawdź kanał.", now=self.now())
                                continue
                            history = None
                    if history is not None:
                        continue
                embed = card("Ogłoszenia", title=report["title"], description=report["body"], colour=WARNING)
                embed.set_footer(text=marker)
                mentions = [discord.Object(id=user_id) for user_id in json.loads(report["mentions_json"])]
                self.store.report_attempt(report["id"])
                nonce = hashlib.blake2b(marker.encode(), digest_size=12).hexdigest()
                async with asyncio.timeout(8):
                    message = await channel.send(content=" ".join(f"<@{user.id}>" for user in mentions), embed=embed, nonce=nonce,
                        allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=mentions, replied_user=False))
                self.store.report_sent(report["id"], message.id)
            except NETWORK_ERRORS as error:
                self.store.report_failed(report["id"], type(error).__name__, now=self.now())
                self.store.error(campaign["id"], "Raport nie został potwierdzony. Sprawdź dostęp bota do kanału raportów.", now=self.now())
                log_error(LOG, "Nie udało się wysłać raportu odczytania", error)

    async def process(self, campaign, *, early=False):
        task = asyncio.current_task()
        self.jobs.add(task)
        try:
            async with self.lock(campaign["id"]):
                self.ensure_open()
                campaign = self.store.get(campaign["guild_id"], campaign["id"])
                if early:
                    campaign = self.store.close_read_window(campaign["guild_id"], campaign["id"], now=self.now())
                self.reconcile_events(campaign)
                guild = self.bot.get_guild(campaign["guild_id"])
                if guild is None:
                    return
                if campaign["status"] in {"finished", "cancelled"}:
                    await self.publish_reports(guild, campaign)
                    return
                if self.now() < campaign["read_deadline"]:
                    self.store.finish_if_done(campaign["id"])
                    return
                try:
                    discipline = self.discipline(guild)
                    channel, message = await self.source(guild, campaign)
                    await self.scan(message, campaign)
                    # Eligibility is rechecked before the public missing list.
                    if campaign["phase"] == "read":
                        await self.refresh_audience(guild, channel, campaign)
                    self.store.open_grace(campaign, now=self.now())
                    await self.publish_reports(guild, campaign)
                    if not self.store.reminders_announced(campaign["id"]):
                        return
                    self.store.clear_error(campaign["id"])
                    for row in self.store.members(campaign["id"], "pending")[:25]:
                        self.ensure_open()
                        member = await self.eligible_member(guild, channel, campaign, row["user_id"])
                        if member is None:
                            continue
                        if not self.store.begin_reminder(campaign["id"], row["user_id"], now=self.now()):
                            continue
                        deadline = self.now() + GRACE_SECONDS
                        try:
                            async with asyncio.timeout(8):
                                await member.send(f"📣 Potwierdź odczytanie ogłoszenia reakcją {campaign['emoji']}:\n"
                                    f"{self.store.link(campaign)}\n\nMasz jeszcze **2 godziny**, do <t:{deadline}:f>. "
                                    "Brak reakcji oznacza ostrzeżenie; 3 warny zamieniają się w minus, a 3 minusy w degradację.",
                                    allowed_mentions=discord.AllowedMentions.none())
                            self.store.dm_result(campaign["id"], row["user_id"], "sent")
                        except discord.Forbidden:
                            self.store.dm_result(campaign["id"], row["user_id"], "blocked")
                        except NETWORK_ERRORS as error:
                            self.store.dm_result(campaign["id"], row["user_id"], "unknown")
                            log_error(LOG, "Nie potwierdzono dostarczenia przypomnienia PV", error)
                    # Re-fetch immediately before consequences, not from a stale
                    # pre-DM snapshot or a cached reaction count.
                    due = self.store.due_members(campaign["id"], now=self.now())
                    if due:
                        channel, message = await self.source(guild, campaign)
                        await self.scan(message, campaign)
                    for row in self.store.due_members(campaign["id"], now=self.now())[:25]:
                        self.ensure_open()
                        member = await self.eligible_member(guild, channel, campaign, row["user_id"])
                        if member is None:
                            continue
                        result = await discipline.record(guild, row["user_id"], f"ack:{campaign['id']}:{row['user_id']}", "warn",
                            f"Brak reakcji {campaign['emoji']} na ogłoszenie {self.store.link(campaign)} po przypomnieniu i dodatkowych 2 godzinach.",
                            campaign["actor_id"], guard=lambda uid=row["user_id"]:
                                self.store.still_due(campaign["id"], uid, now=self.now()))
                        if result is None:
                            continue
                        self.store.punished(campaign, row["user_id"], result, now=self.now())
                    await self.publish_reports(guild, campaign)
                    self.store.finish_if_done(campaign["id"])
                except discord.NotFound as error:
                    # Only the source message path is allowed to cancel; a
                    # missing report channel must pause instead of hiding work.
                    try:
                        await self.source(guild, campaign)
                    except discord.NotFound:
                        self.cancel_campaign(guild.id, campaign["id"], "Ogłoszenie lub kanał źródłowy usunięto; pozostałe kary anulowane.")
                    else:
                        self.store.error(campaign["id"], "Kanał raportów jest niedostępny; sprawdzanie wstrzymano.", now=self.now())
                    log_error(LOG, "Brak wiadomości lub kanału sprawdzania", error)
                except (UserError, *NETWORK_ERRORS) as error:
                    self.store.error(campaign["id"], str(error) if isinstance(error, UserError) else type(error).__name__, now=self.now())
                    log_error(LOG, "Sprawdzanie odczytów wstrzymane do poprawnego odczytu danych", error)
        finally:
            self.jobs.discard(task)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        if self.closing or not payload.guild_id:
            return
        campaign = self.store.by_message(payload.guild_id, payload.message_id)
        if campaign and emoji_key(payload.emoji) == campaign["emoji_key"]:
            self.store.acknowledge(campaign["id"], [payload.user_id], now=self.now())

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        if not self.closing and payload.guild_id:
            campaign = self.store.by_message(payload.guild_id, payload.message_id)
            if campaign:
                self.cancel_campaign(payload.guild_id, campaign["id"], "Ogłoszenie usunięto; pozostałe kary anulowane.")

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload):
        if not self.closing and payload.guild_id:
            for message_id in payload.message_ids:
                campaign = self.store.by_message(payload.guild_id, message_id)
                if campaign:
                    self.cancel_campaign(payload.guild_id, campaign["id"], "Ogłoszenie usunięto; pozostałe kary anulowane.")

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        if not self.closing:
            for campaign in self.store.active(now=2**63 - 1):
                if campaign["guild_id"] == channel.guild.id and campaign["channel_id"] == channel.id:
                    self.cancel_campaign(channel.guild.id, campaign["id"], "Kanał ogłoszenia usunięto; pozostałe kary anulowane.")

    @tasks.loop(seconds=60)
    async def poll(self):
        for campaign in self.store.work(now=self.now()):
            if self.closing:
                break
            try:
                await self.process(campaign)
            except Exception as error:
                log_error(LOG, "Nieoczekiwany błąd sprawdzania odczytu", error)

    @poll.before_loop
    async def before_poll(self):
        await self.bot.wait_until_ready()

    async def cog_load(self):
        self.poll.start()

    async def cog_unload(self):
        self.closing = True
        timer = self.poll.get_task()
        self.poll.cancel()
        if timer:
            await asyncio.gather(timer, return_exceptions=True)
        jobs = [task for task in self.jobs if task is not asyncio.current_task()]
        for task in jobs:
            task.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)


async def setup(bot):
    await bot.add_cog(Acknowledgements(bot))
