import asyncio
import io
import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from html import escape
from urllib.parse import urlsplit

import discord
from utils.style import card
import aiohttp

from commands.ticket_store import TicketStore, now_seconds
from utils.common import UserError, admin, has_role, log_error


log = logging.getLogger("discordbot.ticket")
NO_MENTIONS = discord.AllowedMentions.none()
DAY = 86400
MAX_MESSAGES = 20_000
PRIORITIES = ("niski", "normalny", "wysoki", "pilny")


def can_close(ticket, actor_id, *, staff=False, administrator=False):
    return ticket["author_id"] == actor_id or staff or administrator


def is_text(channel):
    return getattr(channel, "type", None) == discord.ChannelType.text


def check_private_logs(guild, channel, allowed_roles):
    if not is_text(channel) or channel.guild.id != guild.id:
        raise UserError("Wskaż kanał tekstowy logów z tego serwera.")
    permissions = channel.permissions_for(guild.me)
    if not (permissions.view_channel and permissions.send_messages
            and permissions.read_message_history and permissions.attach_files):
        raise UserError("Bot potrzebuje w logach dostępu, wysyłania, historii i załączników.")
    if channel.permissions_for(guild.default_role).view_channel:
        raise UserError("Ukryj kanał logów przed rolą @everyone.")
    for target, overwrite in channel.overwrites.items():
        if not overwrite.view_channel or target.id == guild.me.id:
            continue
        if isinstance(target, discord.Role) and (target.id in allowed_roles or target.permissions.administrator):
            continue
        raise UserError("Dostęp do logów mogą mieć tylko bot, właściwe role supportu i administratorzy.")
    return channel


def ticket_overwrites(guild, ticket, category, participants, locked=False):
    read = dict(view_channel=True, read_message_history=True)
    write = dict(send_messages=not locked, attach_files=not locked)
    threads = dict(create_public_threads=False, create_private_threads=False, send_messages_in_threads=False)
    role = guild.get_role(category["role_id"])
    if role is None:
        raise UserError("Rola supportu tej kategorii została usunięta.")
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False, **threads),
        role: discord.PermissionOverwrite(**read, **write, **threads),
        guild.me: discord.PermissionOverwrite(**read, send_messages=True, attach_files=True,
                                              manage_channels=True, embed_links=True),
    }
    for user_id in {ticket["author_id"], *participants} - {guild.me.id}:
        member = guild.get_member(user_id) or discord.Object(id=user_id, type=discord.Member)
        overwrites[member] = discord.PermissionOverwrite(**read, **write, **threads)
    return overwrites


def attachment_link(attachment):
    label = escape(attachment.filename)
    try:
        url = urlsplit(attachment.url)
        if url.scheme == "https" and url.hostname and not (url.username or url.password):
            return f'<li><a href="{escape(attachment.url, quote=True)}" rel="noopener noreferrer">{label}</a></li>'
    except ValueError:
        pass
    return f"<li>{label}</li>"


def transcript_parts(messages, number, category, reason, limit=7_500_000):
    heading = f"Zgłoszenie #{int(number)}"
    head = (
        '<!doctype html><html lang="pl"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'">'
        f'<title>{heading}</title><style>body{{max-width:64rem;margin:2rem auto;padding:1rem;font:16px system-ui}}'
        'article{border-top:1px solid #aaa;padding:.75rem}pre{font:inherit;white-space:pre-wrap;overflow-wrap:anywhere}</style>'
        f'<h1>{heading}</h1><p>Kategoria: {escape(category)}</p><p>Powód zamknięcia: {escape(reason)}</p>'
    ).encode()
    tail = b"</html>"
    current = bytearray(head)
    parts = []
    for message in messages:
        author = escape(message.author.display_name)
        timestamp = message.created_at.isoformat()
        attachments = "".join(map(attachment_link, message.attachments))
        line = (
            f"<article><header><strong>{author}</strong> · {int(message.author.id)} · "
            f'<time datetime="{timestamp}">{timestamp}</time></header><pre>{escape(message.content)}</pre>'
            f"{'<ul>' + attachments + '</ul>' if attachments else ''}</article>"
        ).encode()
        if len(head) + len(line) + len(tail) > limit:
            raise UserError("Wiadomość przekracza rozmiar transkryptu. Kanał został zachowany.")
        if len(current) + len(line) + len(tail) > limit:
            if len(parts) >= 2:
                raise UserError("Transkrypt przekracza limit trzech załączników. Kanał został zachowany.")
            parts.append(bytes(current) + tail)
            current = bytearray(head)
        current.extend(line)
    return [*parts, bytes(current) + tail]


def after_timestamp(timestamp):
    return discord.Object(id=discord.utils.time_snowflake(datetime.fromtimestamp(timestamp, UTC), high=True))


async def find_own_message(channel, content, since, bot_id):
    count = 0
    async for message in channel.history(after=after_timestamp(since - 30), limit=1001, oldest_first=False):
        if message.author.id == bot_id and message.content == content:
            return message
        count += 1
        if count >= 1001:
            raise UserError("Nie można potwierdzić poprzedniego zapisu w historii kanału.")
    return None


class TicketService:
    def __init__(self, bot, render_controls):
        self.bot = bot
        self.store = TicketStore(bot.db)
        self.render_controls = render_controls
        self.locks = {}

    @asynccontextmanager
    async def locked(self, ticket_id):
        entry = self.locks.setdefault(ticket_id, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                yield self.store.get(ticket_id)
        finally:
            entry[1] -= 1
            if not entry[1]:
                self.locks.pop(ticket_id, None)

    async def get_channel(self, guild, channel_id):
        if channel_id is not None:
            try:
                return await guild.fetch_channel(channel_id)
            except discord.NotFound:
                pass
        return None

    async def room(self, guild, ticket):
        channel = await self.get_channel(guild, ticket["channel_id"])
        if not is_text(channel):
            raise UserError("Kanał tego zgłoszenia jest niedostępny.")
        return channel

    def category(self, ticket):
        return self.store.category(ticket["guild_id"], ticket["cat_key"])

    async def logs(self, guild, channel_id, extra_role):
        roles = {cat["role_id"] for cat in self.store.categories(guild.id) if cat["logs_id"] == channel_id}
        return check_private_logs(guild, await self.get_channel(guild, channel_id), roles | {extra_role})

    def authorize(self, ticket, interaction, *, owner_ok=False):
        staff = has_role(interaction, self.category(ticket)["role_id"])
        if admin(interaction) or staff or (owner_ok and can_close(ticket, interaction.user.id)):
            return
        if owner_ok:
            raise UserError("Tę operację może wykonać autor zgłoszenia, właściwy support lub administrator.")
        raise UserError("Tę operację może wykonać właściwy support lub administrator.")

    async def refresh(self, guild, ticket, room=None):
        if not ticket["channel_id"] or ticket["status"] in {"deleted", "deleting", "creating", "failed"}:
            return
        try:
            room = room or await self.room(guild, ticket)
            embed, view = self.render_controls(ticket, self.category(ticket))
            marker = f"Panel zgłoszenia #{ticket['number']}"
            controls_id = ticket["controls_id"]
            if controls_id is None:
                existing = await find_own_message(room, marker, ticket["created_at"], guild.me.id)
                controls_id = existing.id if existing else None
            if controls_id is not None:
                try:
                    await room.get_partial_message(controls_id).edit(embed=embed, view=view, allowed_mentions=NO_MENTIONS)
                    self.store.set_controls(ticket["id"], controls_id)
                    return
                except discord.NotFound:
                    pass
            message = await room.send(marker, embed=embed, view=view, allowed_mentions=NO_MENTIONS)
            self.store.set_controls(ticket["id"], message.id)
        except (discord.HTTPException, UserError) as error:
            log_error(log, "Nie udało się odświeżyć panelu zgłoszenia", error)

    async def finish_open(self, guild, ticket):
        if ticket["status"] == "failed":
            raise UserError("Zgłoszenie nie zostało utworzone. Użyj nowego formularza.")
        if ticket["status"] != "creating":
            return ticket
        channel = None
        confirmed_absent = False
        phase = "lookup"
        try:
            marker = f"discordbot-ticket:{guild.id}:{ticket['id']}"
            channel = await self.get_channel(guild, ticket["channel_id"])
            if channel is None:
                channel = next((item for item in await guild.fetch_channels()
                                if is_text(item) and item.topic == marker), None)
                confirmed_absent = channel is None
            if is_text(channel) and channel.topic == marker:
                self.store.set_channel(ticket["id"], channel.id)
            phase = "configuration"
            category = self.category(ticket)
            if category is None:
                raise UserError("Kategoria zgłoszenia jest niedostępna. Poproś administratora o poprawienie konfiguracji.")
            overwrites = ticket_overwrites(guild, ticket, category, [])
            if channel is None:
                parent = await self.get_channel(guild, category["parent_id"])
                if getattr(parent, "type", None) != discord.ChannelType.category:
                    raise UserError("Kategoria kanałów została usunięta. Poproś administratora o poprawienie konfiguracji.")
                permissions = parent.permissions_for(guild.me)
                if not permissions.manage_channels:
                    raise UserError("Bot potrzebuje w kategorii ticketów uprawnienia Zarządzanie kanałami. "
                                    "Poproś administratora o ich nadanie i otwórz nowy formularz.")
                phase = "create"
                channel = await guild.create_text_channel(
                    f"ticket-{ticket['number']}", category=parent, topic=marker, overwrites=overwrites,
                    reason=f"Utworzenie zgłoszenia #{ticket['number']}",
                )
            if not is_text(channel) or channel.topic != marker or channel.category_id != category["parent_id"]:
                raise UserError("Kanał zgłoszenia ma zmieniony temat lub kategorię. Poproś administratora o ich sprawdzenie.")
            actual = {target.id: value for target, value in channel.overwrites.items()}
            expected = {target.id: value for target, value in overwrites.items()}
            # Older panels granted this bit to the bot. Discord restricts setting
            # it in channel overwrites to guild administrators; global Manage
            # Roles remains responsible for later permission edits.
            bot_overwrite = actual.get(guild.me.id)
            if bot_overwrite is not None and bot_overwrite.manage_roles is True:
                bot_overwrite.manage_roles = None
            if actual != expected:
                raise UserError("Kanał zgłoszenia ma zmieniony temat lub uprawnienia. Poproś administratora o ich sprawdzenie.")
            self.store.set_channel(ticket["id"], channel.id)
            phase = "form"
            heading = f"Formularz zgłoszenia #{ticket['number']}"
            if not await find_own_message(channel, heading, ticket["created_at"], guild.me.id):
                embed = card("Tickety", description=f"Autor <@{ticket['author_id']}> · {category['label']}")
                for question, answer in json.loads(ticket["answers"]):
                    embed.add_field(name=question, value=answer, inline=False)
                await channel.send(heading, embed=embed, allowed_mentions=NO_MENTIONS, nonce=f"tkf-{ticket['id']}")
            self.store.status(ticket["id"], "open")
            opened = self.store.get(ticket["id"])
            await self.refresh(guild, opened, channel)
            return opened
        except (discord.HTTPException, UserError, OSError, TimeoutError, aiohttp.ClientError,
                TypeError, ValueError, AttributeError) as error:
            permanent = (isinstance(error, (UserError, TypeError, ValueError, AttributeError))
                         or isinstance(error, discord.HTTPException) and 400 <= error.status < 500 and error.status != 429)
            failed = confirmed_absent and channel is None and permanent
            if failed:
                self.store.status(ticket["id"], "failed")
            else:
                self.store.retry_later(ticket["id"], now_seconds() + 120)
            log.warning("ticket.open.failed guild=%s ticket=%s phase=%s released=%s status=%s code=%s",
                        guild.id, ticket["id"], phase, failed, getattr(error, "status", None), getattr(error, "code", None))
            if isinstance(error, UserError):
                raise
            log_error(log, "Nie udało się utworzyć kanału", error)
            if failed:
                if isinstance(error, discord.Forbidden):
                    raise UserError("Discord odmówił utworzenia kanału. Administrator musi sprawdzić uprawnienia bota "
                                    "Zarządzanie kanałami i dostęp do kategorii ticketów. "
                                    "Po poprawieniu uprawnień otwórz nowy formularz.") from error
                raise UserError("Nie udało się utworzyć kanału. Rezerwacja została zwolniona. "
                                "Poproś administratora o sprawdzenie konfiguracji i logu bota, a potem spróbuj ponownie.") from error
            raise UserError("Tworzenie zgłoszenia zostanie ponowione, kiedy Discord odzyska dostęp.") from error

    async def recover_opening(self, guild, author_id, cat_key):
        """Reconcile an older reservation before a new form reaches the quota check."""
        for pending in self.store.creating_for(guild.id, author_id, cat_key):
            try:
                opened = await self.open(guild, pending)
            except UserError:
                if self.store.get(pending["id"])["status"] != "failed":
                    raise
            else:
                if opened["status"] in {"open", "closing", "closed"}:
                    return opened
        return None

    async def open(self, guild, reserved):
        async with self.locked(reserved["id"]) as ticket:
            return await self.finish_open(guild, ticket)

    async def finish_close(self, guild, ticket):
        if not self.bot.intents.message_content:
            raise UserError("Włącz Message Content Intent, aby zapisać transkrypt.")
        category = self.category(ticket)
        archive = self.store.archive(ticket["archive_id"])
        try:
            room = await self.room(guild, ticket)
            log_id = archive["log_channel_id"] or category["logs_id"]
            destination = await self.logs(guild, log_id, category["role_id"])
            if not room.permissions_for(guild.me).read_message_history:
                raise UserError("Bot potrzebuje dostępu do historii kanału zgłoszenia.")
            await room.edit(overwrites=ticket_overwrites(
                guild, ticket, category, self.store.participants(ticket["id"]), locked=True,
            ), reason="Zapis transkryptu zgłoszenia")
            self.store.archive_destination(archive["id"], destination.id)
            marker = f"Archiwum zgłoszenia #{ticket['number']} · zapis {archive['id']}"
            posted = await find_own_message(destination, marker, archive["requested_at"], guild.me.id)
            if posted is None:
                messages = [msg async for msg in room.history(limit=MAX_MESSAGES + 1, oldest_first=True)]
                if len(messages) > MAX_MESSAGES:
                    raise UserError("Historia przekracza limit 20 000 wiadomości. Kanał został zachowany.")
                chunks = transcript_parts(messages, ticket["number"], category["label"], archive["reason"])
                files = [discord.File(io.BytesIO(part), filename=f"ticket-{ticket['number']}-{index}.html")
                         for index, part in enumerate(chunks, 1)]
                posted = await destination.send(marker, files=files, nonce=f"tka-{archive['id']}", allowed_mentions=NO_MENTIONS)
            prefs = self.store.preferences(guild.id)
            self.store.finish_close(ticket["id"], archive["id"], posted.id, now_seconds(), prefs["retention_days"])
            await self.refresh(guild, self.store.get(ticket["id"]), room)
        except (discord.HTTPException, UserError) as error:
            self.store.retry_later(ticket["id"], now_seconds() + 120)
            await self.refresh(guild, self.store.get(ticket["id"]))
            if isinstance(error, UserError):
                raise
            log_error(log, "Nie udało się zapisać transkryptu", error)
            raise UserError("Zapis transkryptu się nie udał. Popraw dostęp do historii i logów, a potem ponów zamknięcie.") from error

    async def finish_mutation(self, guild, ticket):
        action = ticket["pending_action"]
        value = ticket["pending_value"]
        participants = self.store.participants(ticket["id"])
        category = self.category(ticket)
        try:
            room = await self.room(guild, ticket)
            if action == "add":
                participants.append(int(value))
            if action == "remove":
                participants = [user_id for user_id in participants if user_id != int(value)]
            options = {}
            if action == "category-change":
                category = self.store.category(guild.id, value)
                parent = await self.get_channel(guild, category["parent_id"])
                if getattr(parent, "type", None) != discord.ChannelType.category:
                    raise UserError("Docelowa kategoria kanałów jest niedostępna.")
                options.update(category=parent, sync_permissions=False)
            await room.edit(overwrites=ticket_overwrites(guild, ticket, category, participants),
                            reason="Zmiana dostępu do zgłoszenia", **options)
            self.store.end_mutation(ticket, now_seconds())
            await self.refresh(guild, self.store.get(ticket["id"]), room)
        except (discord.HTTPException, UserError) as error:
            self.store.retry_later(ticket["id"], now_seconds() + 120)
            if isinstance(error, UserError):
                raise
            log_error(log, "Nie udało się zmienić dostępu", error)
            raise UserError("Discord nie potwierdził zmiany. Bot ponowi tę operację.") from error

    async def verify_archive(self, guild, ticket):
        archive = self.store.archive(ticket["archive_id"])
        if not archive or not archive["log_message_id"]:
            raise UserError("Przed usunięciem zapisz transkrypt.")
        if not archive["purged_at"]:
            destination = await self.logs(guild, archive["log_channel_id"], self.category(ticket)["role_id"])
            try:
                await destination.fetch_message(archive["log_message_id"])
            except discord.NotFound:
                raise UserError("Brakuje transkryptu w logach. Kanał zgłoszenia został zachowany.") from None

    async def finish_delete(self, guild, ticket, checked=False):
        room = await self.get_channel(guild, ticket["channel_id"])
        if room:
            if not checked:
                await self.verify_archive(guild, ticket)
            try:
                await room.delete(reason=f"Usunięcie zgłoszenia #{ticket['number']}")
            except discord.NotFound:
                pass
        self.store.status(ticket["id"], "deleted")

    async def manage(self, interaction, ticket_id, action, value=None):
        guild = interaction.guild
        async with self.locked(ticket_id) as ticket:
            if ticket is None or ticket["guild_id"] != guild.id or ticket["channel_id"] != interaction.channel_id:
                raise UserError("Wykonaj tę operację w kanale zgłoszenia.")
            self.authorize(ticket, interaction, owner_ok=action in {"close", "reopen"})
            if ticket["pending_action"]:
                raise UserError("Bot kończy poprzednią zmianę dostępu. Spróbuj ponownie za chwilę.")
            now = now_seconds()
            category = self.category(ticket)
            if action == "close":
                if not self.bot.intents.message_content:
                    raise UserError("Włącz Message Content Intent, aby zapisać transkrypt.")
                if ticket["status"] == "open" and (not value or len(value) > 500):
                    raise UserError("Wpisz powód zamknięcia o długości od 1 do 500 znaków.")
                closing = self.store.begin_close(ticket, interaction.user.id, value, now)
                await self.finish_close(guild, closing)
                return f"Zamknięto zgłoszenie #{ticket['number']} i zapisano transkrypt."
            if action == "delete":
                if ticket["status"] != "closed" or not ticket["archive_id"] or ticket["archive_id"] != value:
                    raise UserError("Potwierdzenie nie dotyczy aktualnego zamknięcia zgłoszenia.")
                await self.verify_archive(guild, ticket)
                self.store.status(ticket_id, "deleting")
                await self.finish_delete(guild, self.store.get(ticket_id), checked=True)
                return f"Usunięto kanał zgłoszenia #{ticket['number']}."
            if action == "reopen":
                if ticket["status"] != "closed" or now >= ticket["closed_at"] + self.store.preferences(guild.id)["archive_days"] * DAY:
                    raise UserError("Ponowne otwarcie jest dostępne w okresie archiwizacji zamkniętego zgłoszenia.")
                await self.finish_mutation(guild, self.store.begin_mutation(ticket, action))
                return f"Ponownie otwarto zgłoszenie #{ticket['number']}."
            if ticket["status"] != "open":
                raise UserError("Ta operacja jest dostępna dla otwartego zgłoszenia.")
            if action == "claim":
                if ticket["assigned_id"] and ticket["assigned_id"] != interaction.user.id:
                    raise UserError("Zgłoszenie ma przydział. Użyj przekazania.")
                self.store.assign(ticket_id, interaction.user.id)
                result = "Przydzielono zgłoszenie Tobie."
            elif action in {"transfer", "add"}:
                try:
                    member = await guild.fetch_member(int(value))
                except discord.NotFound:
                    raise UserError("Wybierz osobę należącą do tego serwera.") from None
                if member.bot:
                    raise UserError("Wybierz osobę z serwera.")
                if action == "transfer":
                    if not (member.guild_permissions.administrator or member.get_role(category["role_id"])):
                        raise UserError("Wybierz właściwy support lub administratora.")
                    self.store.assign(ticket_id, member.id)
                    result = f"Przekazano zgłoszenie do <@{member.id}>."
                else:
                    participants = self.store.participants(ticket_id)
                    if member.id == ticket["author_id"] or member.id in participants:
                        raise UserError("Ta osoba ma już dostęp do zgłoszenia.")
                    if len(participants) >= 75:
                        raise UserError("Osiągnięto limit dodatkowych uczestników.")
                    await self.finish_mutation(guild, self.store.begin_mutation(ticket, action, member.id))
                    return f"Dodano <@{member.id}> jako uczestnika."
            elif action == "remove":
                if int(value) not in self.store.participants(ticket_id):
                    raise UserError("Ta osoba nie jest dodatkowym uczestnikiem.")
                await self.finish_mutation(guild, self.store.begin_mutation(ticket, action, value))
                return f"Usunięto <@{value}> z listy uczestników."
            elif action == "category-change":
                if value == ticket["cat_key"]:
                    raise UserError("Zgłoszenie jest już w tej kategorii.")
                await self.finish_mutation(guild, self.store.begin_mutation(ticket, action, value))
                return "Zmieniono kategorię i zwolniono przydział zgłoszenia."
            elif action == "priority":
                if value not in PRIORITIES:
                    raise UserError("Wybierz prawidłowy priorytet.")
                self.store.priority(ticket_id, value)
                result = f"Ustawiono priorytet {value}."
            else:
                raise UserError("Ta operacja jest niedostępna.")
            await self.refresh(guild, self.store.get(ticket_id))
            return result

    def on_message(self, message):
        if not message.guild or message.author.bot or message.webhook_id:
            return
        ticket = self.store.by_channel(message.guild.id, message.channel.id)
        if ticket and ticket["status"] == "open":
            member = message.author
            staff = member.id != ticket["author_id"] and isinstance(member, discord.Member) and (
                member.guild_permissions.administrator or member.get_role(self.category(ticket)["role_id"]))
            self.store.activity(ticket["id"], int(message.created_at.timestamp()), bool(staff))

    async def recent_activity(self, room, ticket):
        if not room.permissions_for(room.guild.me).read_message_history:
            raise UserError("Nie można potwierdzić bezczynności bez dostępu do historii.")
        start = ticket["last_activity"]
        counted = 0
        found = False
        first_known = ticket["first_reply_at"] is not None
        looked_up = set()
        role_id = self.category(ticket)["role_id"]
        async for message in room.history(after=after_timestamp(start), limit=101, oldest_first=True):
            counted += 1
            if message.author.bot or message.webhook_id:
                continue
            member = room.guild.get_member(message.author.id)
            if member is None and message.author.id != ticket["author_id"] and not first_known and message.author.id not in looked_up:
                looked_up.add(message.author.id)
                try:
                    member = await room.guild.fetch_member(message.author.id)
                except discord.NotFound:
                    pass
            staff = member and member.id != ticket["author_id"] and (
                member.guild_permissions.administrator or member.get_role(role_id))
            self.store.activity(ticket["id"], int(message.created_at.timestamp()), bool(staff))
            first_known = first_known or bool(staff)
            found = True
        if counted >= 101 and not found:
            raise UserError("Nie można potwierdzić bezczynności z częściowej historii.")
        return found

    async def maintain_one(self, guild, ticket, now):
        if ticket["pending_action"]:
            await self.finish_mutation(guild, ticket)
        elif ticket["status"] == "creating":
            await self.finish_open(guild, ticket)
        elif ticket["status"] == "closing":
            await self.finish_close(guild, ticket)
        elif ticket["status"] == "deleting":
            await self.finish_delete(guild, ticket)
        elif ticket["status"] == "open" and self.bot.settings(guild.id)["tickets_enabled"]:
            prefs = self.store.preferences(guild.id)
            warned = ticket["warned_at"]
            should_warn = not warned and prefs["warn_hours"] and ticket["last_activity"] + prefs["warn_hours"] * 3600 <= now
            should_close = (warned and prefs["auto_close_hours"] and self.bot.intents.message_content
                            and warned + prefs["auto_close_hours"] * 3600 <= now)
            if not (should_warn or should_close):
                return
            room = await self.room(guild, ticket)
            if await self.recent_activity(room, ticket):
                return
            if self.store.get(ticket["id"])["last_activity"] != ticket["last_activity"]:
                return
            if should_warn:
                note = " Zgłoszenie zostanie zamknięte po dalszej bezczynności." if prefs["auto_close_hours"] and self.bot.intents.message_content else ""
                await room.send(f"Przypomnienie dla <@{ticket['author_id']}>. Zgłoszenie czeka na odpowiedź.{note}",
                                allowed_mentions=discord.AllowedMentions(users=[discord.Object(id=ticket["author_id"])]))
                self.store.warn(ticket["id"], ticket["last_activity"], now)
            elif should_close:
                closing = self.store.begin_close(ticket, guild.me.id, "Automatyczne zamknięcie po ostrzeżeniu o bezczynności.", now)
                await self.finish_close(guild, closing)

    async def sweep(self):
        now = now_seconds()
        self.store.clear_expired_forms(now)
        for due in self.store.due(now):
            guild = self.bot.get_guild(due["guild_id"])
            if guild is None or (due["status"] == "open" and not due["pending_action"]
                                 and not self.bot.settings(guild.id)["tickets_enabled"]):
                self.store.retry_later(due["id"], now + 120)
                continue
            try:
                async with self.locked(due["id"]) as ticket:
                    await self.maintain_one(guild, ticket, now)
            except (discord.HTTPException, UserError) as error:
                self.store.retry_later(due["id"], now + 120)
                log_error(log, "Nie udało się zakończyć operacji na zgłoszeniu", error)
        for archive in self.store.expired_archives(now):
            guild = self.bot.get_guild(archive["guild_id"])
            if guild is None:
                continue
            try:
                room = await self.get_channel(guild, archive["log_channel_id"])
                if room:
                    await room.get_partial_message(archive["log_message_id"]).delete()
                self.store.archive_purged(archive["id"], now)
            except discord.NotFound:
                self.store.archive_purged(archive["id"], now)
            except discord.HTTPException as error:
                log_error(log, "Nie udało się usunąć transkryptu po retencji", error)
