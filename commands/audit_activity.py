from collections import OrderedDict
from time import monotonic

import discord
from discord.ext import commands

from utils.style import ACCENT, DANGER, MUTED, SUCCESS, WARNING, card


VOICE_FLAGS = (
    ("self_mute", "Mikrofon wyciszony przez użytkownika", "Mikrofon włączony"),
    ("self_deaf", "Odsłuch wyłączony przez użytkownika", "Odsłuch włączony"),
    ("mute", "Wyciszono mikrofon na serwerze", "Cofnięto wyciszenie mikrofonu na serwerze"),
    ("deaf", "Wyłączono odsłuch na serwerze", "Cofnięto wyciszenie odsłuchu na serwerze"),
    ("self_stream", "Rozpoczęto transmisję", "Zakończono transmisję"),
    ("self_video", "Włączono kamerę", "Wyłączono kamerę"),
    ("suppress", "Użytkownik został słuchaczem na scenie", "Użytkownik może mówić na scenie"),
)
VOICE_HISTORY_LIMIT = 4096
EDIT_HISTORY_LIMIT = 2048


def clipped(value, limit):
    text = discord.utils.escape_markdown(discord.utils.escape_mentions(str(value)), ignore_links=False)
    return text if len(text) <= limit else f"{text[:limit - 1]}…"


def user_label(user_id, user=None):
    if not user_id:
        return "Nieznany"
    name = getattr(user, "display_name", None) or getattr(user, "name", None)
    return f"<@{user_id}> · `{user_id}`" + (f" · {clipped(name, 100)}" if name else "")


def channel_label(channel_id):
    return f"<#{channel_id}> · `{channel_id}`"


def log_card(title, category, color):
    embed = card("Logi serwera", title=title, colour=color, timestamp=discord.utils.utcnow())
    embed.set_footer(text=f"Dziennik serwera · {category}")
    return embed


def author_id(author, data=None):
    return getattr(author, "id", None) or (data or {}).get("id")


def attachment_info(attachments):
    info = []
    for item in attachments:
        if isinstance(item, dict):
            item_id = item.get("id")
            info.append((str(item_id) if item_id else None, item.get("filename"),
                         item.get("size"), item.get("description")))
        else:
            info.append((str(item.id), item.filename, item.size, getattr(item, "description", None)))
    return info


def attachment_text(info):
    if not info:
        return "Brak załączników"
    lines = []
    for item_id, name, size, _ in info[:5]:
        label = clipped(name or "Załącznik", 88)
        if isinstance(size, int):
            label += f" · {size:,} B".replace(",", " ")
        if item_id:
            label += f" · `{item_id}`"
        lines.append(label)
    if len(info) > 5:
        lines.append(f"… i {len(info) - 5} więcej")
    return "\n".join(lines)


def message_metadata(embed, payload, *, link=False):
    embed.add_field(name="Kanał", value=channel_label(payload.channel_id))
    embed.add_field(name="ID wiadomości", value=f"`{payload.message_id}`")
    created = discord.utils.snowflake_time(payload.message_id)
    embed.add_field(name="Wysłano", value=discord.utils.format_dt(created, "F"))
    if link:
        embed.add_field(
            name="Odnośnik",
            value=f"[Przejdź do wiadomości](https://discord.com/channels/{payload.guild_id}/{payload.channel_id}/{payload.message_id})",
            inline=False,
        )


def changed_voice_flags(before, after):
    changes = []
    for key, enabled, disabled in VOICE_FLAGS:
        old = getattr(before, key, False)
        new = getattr(after, key, False)
        if old != new:
            changes.append(enabled if new else disabled)
    old_request = getattr(before, "requested_to_speak_at", None)
    new_request = getattr(after, "requested_to_speak_at", None)
    if old_request != new_request:
        changes.append("Poproszono o głos na scenie" if new_request else "Zakończono prośbę o głos na scenie")
    return changes


class ActivityEvents:
    def activity_guild(self, guild_id):
        if guild_id is not None and self.enabled(guild_id):
            return self.bot.get_guild(guild_id)
        return None

    def private_tournament_thread(self, payload):
        get_cog = getattr(self.bot, "get_cog", None)
        tournament = get_cog("Tournaments") if get_cog is not None else None
        return tournament is not None and tournament.lobby.contains_thread(payload.guild_id, payload.channel_id)

    def seen_edit(self, payload, edited):
        if edited is None:
            return False
        history = getattr(self, "_activity_edits", None)
        if history is None:
            history = self._activity_edits = OrderedDict()
        key = (payload.guild_id, payload.message_id)
        previous = history.pop(key, None)
        history[key] = edited
        if len(history) > EDIT_HISTORY_LIMIT:
            history.popitem(last=False)
        return previous == edited

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        guild = self.activity_guild(payload.guild_id)
        if guild is None:
            return
        message = payload.cached_message
        author = getattr(message, "author", None)
        embed = log_card("🗑️ Usunięto wiadomość", "Wiadomości", DANGER)
        message_metadata(embed, payload)
        embed.add_field(name="Autor", value=user_label(author_id(author), author), inline=False)
        if self.private_tournament_thread(payload):
            preview = "Podgląd ukryty. Prywatne lobby meczu."
        elif message is None:
            preview = "Treść niedostępna w pamięci bota."
        elif not self.bot.intents.message_content:
            preview = "Podgląd treści wymaga Message Content Intent."
        else:
            preview = clipped(message.content, 900) or "Brak tekstu"
            if message.attachments:
                embed.add_field(
                    name="Załączniki", value=attachment_text(attachment_info(message.attachments)), inline=False,
                )
            if message.embeds:
                embed.add_field(name="Liczba embedów", value=str(len(message.embeds)))
        embed.add_field(name="Treść", value=preview, inline=False)
        await self.emit(guild, embed, source_id=payload.channel_id)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload):
        guild = self.activity_guild(payload.guild_id)
        if guild is None:
            return
        ids = sorted(payload.message_ids)
        cached = sorted(payload.cached_messages, key=lambda message: message.id)
        embed = log_card("🧹 Usunięto wiadomości zbiorczo", "Wiadomości", DANGER)
        embed.add_field(name="Kanał", value=channel_label(payload.channel_id))
        embed.add_field(name="Liczba wiadomości", value=str(len(ids)))
        embed.add_field(name="W pamięci bota", value=str(len(cached)))
        for offset in range(0, min(len(ids), 100), 30):
            values = ", ".join(f"`{mid}`" for mid in ids[offset:min(offset + 30, 100)])
            embed.add_field(name=f"ID wiadomości {offset + 1}–{min(offset + 30, len(ids), 100)}",
                            value=values, inline=False)
        if len(ids) > 100:
            embed.add_field(name="Pozostałe identyfikatory", value=str(len(ids) - 100))
        if self.bot.intents.message_content and not self.private_tournament_thread(payload):
            for message in cached[-4:]:
                author = message.author
                details = [user_label(author_id(author), author), clipped(message.content, 440) or "Brak tekstu"]
                if message.attachments:
                    details.append(f"📎 Załączniki: {len(message.attachments)}")
                embed.add_field(name=f"Podgląd · {message.id}", value="\n".join(details), inline=False)
        await self.emit(guild, embed, source_id=payload.channel_id)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload):
        guild = self.activity_guild(payload.guild_id)
        if guild is None:
            return
        data = payload.data
        before = payload.cached_message
        message_author = getattr(getattr(payload, "message", None), "author", None)
        cached_author = getattr(before, "author", None)
        raw_author_id = (data.get("author") or {}).get("id")
        bot_id = getattr(getattr(self.bot, "user", None), "id", None)
        if bot_id is not None and str(bot_id) in (
            str(raw_author_id), str(author_id(message_author)), str(author_id(cached_author)),
        ):
            return
        private = self.private_tournament_thread(payload)
        show_content = self.bot.intents.message_content and not private
        if "content" not in data and "attachments" not in data and (show_content or not data.get("edited_timestamp")):
            return
        edited = discord.utils.parse_time(data.get("edited_timestamp"))
        text = data.get("content")
        attachments = data.get("attachments")
        old_info = attachment_info(before.attachments) if before and show_content else None
        new_info = attachment_info(attachments) if isinstance(attachments, list) and show_content else None
        text_changed = show_content and isinstance(text, str) and (before is None or text != before.content)
        files_changed = new_info is not None and new_info != old_info
        if before is None:
            # A fresh edit timestamp distinguishes uncached edits from later automatic embed updates.
            if edited is None or abs((discord.utils.utcnow() - edited).total_seconds()) > 60:
                return
        elif not text_changed and not files_changed:
            if show_content or edited is None or edited == before.edited_at:
                return
        if self.seen_edit(payload, edited):
            return
        author = message_author or cached_author
        embed = log_card("✏️ Edytowano wiadomość", "Wiadomości", WARNING)
        message_metadata(embed, payload, link=True)
        embed.add_field(name="Autor", value=user_label(author_id(author, data.get("author")), author), inline=False)
        if text_changed:
            old_text = (clipped(before.content, 880) or "Brak tekstu") if before else "Niedostępna w pamięci bota"
            embed.add_field(name="Treść przed", value=old_text, inline=False)
            embed.add_field(name="Treść po", value=clipped(text, 880) or "Brak tekstu", inline=False)
        if files_changed and (new_info or old_info):
            embed.add_field(name="Załączniki przed", value=attachment_text(old_info) if old_info is not None
                            else "Niedostępne w pamięci bota", inline=False)
            embed.add_field(name="Załączniki po", value=attachment_text(new_info), inline=False)
        if not show_content:
            embed.add_field(name="Podgląd treści", value="Ukryty w prywatnym lobby meczu." if private else
                            "Wymaga Message Content Intent.", inline=False)
        await self.emit(guild, embed, source_id=payload.channel_id)

    def record_voice_session(self, member, before, after):
        history = getattr(self, "_activity_voice_history", None)
        if history is None:
            history = self._activity_voice_history = OrderedDict()
        key = (member.guild.id, member.id)
        previous = history.pop(key, None)
        current = monotonic()
        if after.channel:
            history[key] = (after.channel.id, getattr(after, "session_id", None), current)
            if len(history) > VOICE_HISTORY_LIMIT:
                history.popitem(last=False)
        if previous and before.channel and previous[:2] == (before.channel.id, getattr(before, "session_id", None)):
            elapsed = max(0, int(current - previous[2]))
            hours, rest = divmod(elapsed, 3600)
            minutes, seconds = divmod(rest, 60)
            return f"{hours:02}:{minutes:02}:{seconds:02}"
        return None

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        guild = member.guild
        if not self.enabled(guild.id):
            return
        old_id = getattr(before.channel, "id", None)
        new_id = getattr(after.channel, "id", None)
        if old_id is None and new_id is None:
            return
        changes = changed_voice_flags(before, after) if new_id is not None else []
        if old_id == new_id and not changes:
            return
        if old_id == new_id:
            title, color = "🎛️ Zmieniono stan głosowy", MUTED
        elif old_id is None:
            title, color = "🔊 Dołączono do kanału głosowego", SUCCESS
        elif new_id is None:
            title, color = "🔇 Opuszczono kanał głosowy", WARNING
        else:
            title, color = "🔀 Zmieniono kanał głosowy", ACCENT
        embed = log_card(title, "Głos", color)
        embed.add_field(name="Użytkownik", value=user_label(member.id, member), inline=False)
        if old_id != new_id:
            if old_id:
                embed.add_field(name="Poprzedni kanał", value=channel_label(old_id))
            if new_id:
                embed.add_field(name="Nowy kanał", value=channel_label(new_id))
            duration = self.record_voice_session(member, before, after)
            if duration:
                embed.add_field(name="Czas na poprzednim kanale", value=duration)
        else:
            embed.add_field(name="Kanał", value=channel_label(new_id))
        if changes:
            embed.add_field(name="Zmiany", value="\n".join(f"• {item}" for item in changes), inline=False)
        await self.emit(guild, embed, source_id=new_id or old_id)

    async def log_reaction(self, payload, action):
        guild = self.activity_guild(payload.guild_id)
        if guild is None:
            return
        names = {
            "add": "➕ Dodano reakcję",
            "remove": "➖ Usunięto reakcję",
            "clear": "🧹 Wyczyszczono wszystkie reakcje",
            "clear_emoji": "🧹 Wyczyszczono wybraną reakcję",
        }
        embed = log_card(names[action], "Reakcje", SUCCESS if action == "add" else MUTED)
        message_metadata(embed, payload, link=True)
        emoji = getattr(payload, "emoji", None)
        if emoji:
            text = str(emoji) if emoji.id else clipped(emoji.name, 80)
            if emoji.id:
                text += f" · `{emoji.id}`"
            if getattr(payload, "burst", False):
                text += " · Superreakcja"
            embed.add_field(name="Reakcja", value=text)
        if action in {"add", "remove"}:
            member = getattr(payload, "member", None)
            embed.add_field(name="Właściciel reakcji", value=user_label(payload.user_id, member))
        if message_author := getattr(payload, "message_author_id", None):
            embed.add_field(name="Autor wiadomości", value=user_label(message_author))
        await self.emit(guild, embed, source_id=payload.channel_id)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        await self.log_reaction(payload, "add")

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload):
        await self.log_reaction(payload, "remove")

    @commands.Cog.listener()
    async def on_raw_reaction_clear(self, payload):
        await self.log_reaction(payload, "clear")

    @commands.Cog.listener()
    async def on_raw_reaction_clear_emoji(self, payload):
        await self.log_reaction(payload, "clear_emoji")
