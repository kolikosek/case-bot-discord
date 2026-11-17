from collections import OrderedDict
from datetime import datetime

import discord
from discord.ext import commands

from utils.style import ACCENT, DANGER, MUTED, SUCCESS, WARNING, card


ACTION_TITLES = {
    "guild_update": "Zmieniono ustawienia serwera",
    "channel_create": "Utworzono kanał",
    "channel_update": "Zmieniono kanał",
    "channel_delete": "Usunięto kanał",
    "overwrite_create": "Dodano nadpisanie uprawnień kanału",
    "overwrite_update": "Zmieniono nadpisanie uprawnień kanału",
    "overwrite_delete": "Usunięto nadpisanie uprawnień kanału",
    "kick": "Wyrzucono członka z serwera",
    "member_prune": "Usunięto nieaktywnych członków",
    "ban": "Zbanowano użytkownika",
    "unban": "Odbanowano użytkownika",
    "member_update": "Zmieniono ustawienia członka",
    "member_role_update": "Zmieniono role członka",
    "member_move": "Moderator przeniósł uczestników rozmowy",
    "member_disconnect": "Moderator rozłączył uczestników rozmowy",
    "bot_add": "Dodano bota",
    "role_create": "Utworzono rolę",
    "role_update": "Zmieniono rolę",
    "role_delete": "Usunięto rolę",
    "invite_create": "Utworzono zaproszenie",
    "invite_update": "Zmieniono zaproszenie",
    "invite_delete": "Usunięto zaproszenie",
    "webhook_create": "Utworzono webhook",
    "webhook_update": "Zmieniono webhook",
    "webhook_delete": "Usunięto webhook",
    "emoji_create": "Dodano emoji",
    "emoji_update": "Zmieniono emoji",
    "emoji_delete": "Usunięto emoji",
    "message_delete": "Moderator usunął wiadomość",
    "message_bulk_delete": "Moderator zbiorczo usunął wiadomości",
    "message_pin": "Przypięto wiadomość",
    "message_unpin": "Odpięto wiadomość",
    "integration_create": "Dodano integrację",
    "integration_update": "Zmieniono integrację",
    "integration_delete": "Usunięto integrację",
    "stage_instance_create": "Rozpoczęto scenę",
    "stage_instance_update": "Zmieniono scenę",
    "stage_instance_delete": "Zakończono scenę",
    "sticker_create": "Dodano naklejkę",
    "sticker_update": "Zmieniono naklejkę",
    "sticker_delete": "Usunięto naklejkę",
    "scheduled_event_create": "Utworzono wydarzenie",
    "scheduled_event_update": "Zmieniono wydarzenie",
    "scheduled_event_delete": "Usunięto wydarzenie",
    "thread_create": "Utworzono wątek",
    "thread_update": "Zmieniono wątek",
    "thread_delete": "Usunięto wątek",
    "app_command_permission_update": "Zmieniono dostęp do komendy aplikacji",
    "soundboard_sound_create": "Dodano dźwięk do tablicy",
    "soundboard_sound_update": "Zmieniono dźwięk tablicy",
    "soundboard_sound_delete": "Usunięto dźwięk z tablicy",
    "automod_rule_create": "Utworzono regułę AutoMod",
    "automod_rule_update": "Zmieniono regułę AutoMod",
    "automod_rule_delete": "Usunięto regułę AutoMod",
    "automod_block_message": "AutoMod zablokował wiadomość",
    "automod_flag_message": "AutoMod oznaczył wiadomość",
    "automod_timeout_member": "AutoMod nałożył przerwę",
    "automod_quarantine_user": "AutoMod ograniczył dostęp użytkownika",
    "onboarding_create": "Włączono powitanie nowych członków",
    "onboarding_update": "Zmieniono powitanie nowych członków",
    "onboarding_prompt_create": "Dodano pytanie powitalne",
    "onboarding_prompt_update": "Zmieniono pytanie powitalne",
    "onboarding_prompt_delete": "Usunięto pytanie powitalne",
    "home_settings_create": "Utworzono ustawienia strony głównej",
    "home_settings_update": "Zmieniono ustawienia strony głównej",
}
NEW_ACTION_TITLES = {16: "Zmieniono kolejność kanałów", 33: "Zmieniono kolejność ról"}
AUTOMATIC_ACTIONS = {"automod_block_message", "automod_flag_message", "automod_timeout_member", "automod_quarantine_user"}
CHANGE_LABELS = {
    "name": "Nazwa", "nick": "Pseudonim", "topic": "Temat", "roles": "Role",
    "colour": "Kolor", "permissions": "Uprawnienia", "allow": "Zezwolono na",
    "deny": "Zablokowano", "overwrites": "Nadpisania uprawnień", "channel": "Kanał",
    "position": "Pozycja", "owner": "Właściciel", "timed_out_until": "Przerwa do",
    "mute": "Wyciszenie przez serwer", "deaf": "Ogłuszenie przez serwer",
    "slowmode_delay": "Tryb spowolniony (s)", "enabled": "Włączone",
    "archived": "Archiwizacja", "locked": "Blokada", "nsfw": "Ograniczenie wiekowe",
    "description": "Opis", "user_limit": "Limit uczestników", "bitrate": "Bitrate",
    "expires_at": "Wygaśnięcie", "max_uses": "Limit użyć", "max_age": "Ważność (s)",
    "verification_level": "Poziom weryfikacji", "preferred_locale": "Język",
}
SENSITIVE_FIELDS = ("token", "secret", "password", "credential", "api_key")
MAX_SEEN_ENTRIES = 2048


def clean(value, limit=250):
    text = str(value).replace("\r", " ").replace("\n", " ").replace("\u2028", " ").replace("\u2029", " ")
    text = discord.utils.escape_markdown(discord.utils.escape_mentions(text), ignore_links=False)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def identify(value=None, *, object_id=None, kind=None):
    object_id = getattr(value, "id", object_id)
    name = getattr(value, "display_name", None) or getattr(value, "name", None)
    if not isinstance(object_id, int) or object_id <= 0:
        return clean(name) if name else "Brak danych"
    if kind == "user":
        ref = f"<@{object_id}>"
    elif kind in {"channel", "thread"}:
        ref = f"<#{object_id}>"
    elif kind == "role":
        ref = f"<@&{object_id}>"
    else:
        ref = ""
    parts = [item for item in (clean(name, 100) if name else "", ref, f"`{object_id}`") if item]
    return " · ".join(parts)


def format_value(value, *, nested=False):
    if value is None:
        return "—"
    if isinstance(value, datetime):
        return discord.utils.format_dt(value, "F")
    if isinstance(value, bool):
        return "Tak" if value else "Nie"
    if isinstance(value, discord.Permissions):
        flags = [name.replace("_", " ") for name, enabled in value if enabled]
        names = ", ".join(flags[:4])
        return f"`{value.value}` · {names}" + (f" +{len(flags) - 4}" if len(flags) > 4 else "") if flags else "`0`"
    if isinstance(value, discord.Colour):
        return f"`#{value.value:06x}`"
    if isinstance(value, discord.Asset):
        return "Zmieniono grafikę"
    if isinstance(value, (list, tuple)) and not nested:
        preview = ", ".join(format_value(item, nested=True) for item in value[:3])
        return (preview or "—") + (f" · +{len(value) - 3}" if len(value) > 3 else "")
    if isinstance(value, (dict, list, tuple, set)):
        return f"{len(value)} pozycji"
    if isinstance(value, str):
        return clean(value, 160) or "—"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, discord.Role):
        return identify(value, kind="role")
    if isinstance(value, discord.abc.GuildChannel):
        return identify(value, kind="channel")
    if isinstance(value, (discord.Member, discord.User)):
        return identify(value, kind="user")
    if isinstance(getattr(value, "id", None), int):
        return identify(value)
    label = getattr(value, "name", None)
    return clean(label, 80) if isinstance(label, str) else "Zmieniono"


def audit_diff(entry):
    try:
        return dict(entry.before), dict(entry.after)
    except (AttributeError, KeyError, TypeError, ValueError):
        # Discord can omit resource data from gateway-delivered audit entries.
        return {}, {}


def audit_target(entry):
    try:
        return entry.target
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def permission_change(old, new):
    previous = {name for name, enabled in old if enabled} if isinstance(old, discord.Permissions) else set()
    current = {name for name, enabled in new if enabled} if isinstance(new, discord.Permissions) else set()
    parts = []
    for sign, flags in (("+", current - previous), ("−", previous - current)):
        if flags:
            preview = ", ".join(name.replace("_", " ") for name in sorted(flags)[:5])
            overflow = f" · +{len(flags) - 5} innych" if len(flags) > 5 else ""
            parts.append(f"{sign} {preview}{overflow}")
    return " | ".join(parts)


def add_changes(embed, name, before, after):
    if name == "member_role_update":
        for title, roles in (("Dodano role", after.get("roles")), ("Odebrano role", before.get("roles"))):
            if roles:
                rows = [identify(role, kind="role") for role in roles[:6]]
                if len(roles) > len(rows):
                    rows.append(f"… i {len(roles) - len(rows)} kolejnych ról")
                embed.add_field(name=title, value="\n".join(rows), inline=False)
        return

    rows = []
    for key in dict.fromkeys((*before, *after)):
        if any(fragment in key.lower() for fragment in SENSITIVE_FIELDS):
            continue
        old, new = before.get(key), after.get(key)
        if old == new:
            continue
        label = CHANGE_LABELS.get(key, clean(key.replace("_", " "), 60).capitalize())
        delta = permission_change(old, new) if isinstance(old, discord.Permissions) or isinstance(new, discord.Permissions) else ""
        values = delta or f"{format_value(old)} → {format_value(new)}"
        rows.append(f"**{label}** · {values}")
    if not rows:
        return
    lines = []
    for row in rows[:8]:
        line = row if len(row) <= 430 else row[:429] + "…"
        if sum(len(item) + 1 for item in lines) + len(line) > 950:
            break
        lines.append(line)
    if len(rows) > len(lines):
        lines.append(f"… i {len(rows) - len(lines)} kolejnych zmian")
    embed.add_field(name="Przed → po", value="\n".join(lines), inline=False)


def moderation_embed(entry):
    action = entry.action
    name = action.name
    title = ACTION_TITLES.get(name, NEW_ACTION_TITLES.get(action.value, f"Akcja serwera · typ {action.value}"))
    before, after = audit_diff(entry)
    colour = DANGER if name in {"ban", "kick", "member_disconnect"} or name.endswith("_delete") else ACCENT
    emoji = "🛡️"
    timeout_change = name == "member_update" and ("timed_out_until" in before or "timed_out_until" in after)
    if timeout_change:
        previous, until = before.pop("timed_out_until", None), after.pop("timed_out_until", None)
        if until is None:
            title, colour, emoji = "Cofnięto przerwę", SUCCESS, "🔓"
        elif isinstance(previous, datetime) and previous > entry.created_at:
            title, colour, emoji = "Zmieniono czas przerwy", WARNING, "⏱️"
        else:
            title, colour, emoji = "Nałożono przerwę", WARNING, "⏱️"

    embed = card("Logi serwera", title=f"{emoji} {title}", colour=colour, timestamp=entry.created_at)
    embed.set_footer(text=f"Audyt Discorda · wpis {entry.id}")
    actor = identify(entry.user, object_id=entry.user_id, kind="user")
    if name in AUTOMATIC_ACTIONS:
        actor = "AutoMod · automatyczna reguła Discorda"
    embed.add_field(name="Wykonawca", value=actor)
    target = audit_target(entry)
    target_id = getattr(target, "id", getattr(entry, "_target_id", None))
    target_kind = "user" if name == "message_delete" else action.target_type
    if name == "message_bulk_delete":
        target_kind = "channel"
    if target_id or target is not None:
        label = "Autor wiadomości" if name == "message_delete" else "Dotyczy"
        value = identify(target, object_id=target_id, kind=target_kind)
        if value == "Brak danych" and getattr(target, "code", None):
            value = "Zaproszenie"
        embed.add_field(name=label, value=value)
    if timeout_change:
        if isinstance(until, datetime):
            embed.add_field(name="Przerwa do", value=f"{discord.utils.format_dt(until, 'F')} · {discord.utils.format_dt(until, 'R')}")
        if isinstance(previous, datetime):
            embed.add_field(name="Poprzedni termin", value=discord.utils.format_dt(previous, "F"))

    extra = entry.extra
    channel = getattr(extra, "channel", None)
    channel_id = getattr(channel, "id", None)
    if channel_id:
        embed.add_field(name="Kanał", value=identify(channel, kind="channel"))
    for key, label in (
        ("count", "Liczba pozycji"), ("members_removed", "Usunięci członkowie"),
        ("delete_member_days", "Dni bez aktywności"), ("message_id", "ID wiadomości"),
        ("automod_rule_name", "Reguła AutoMod"), ("integration_type", "Typ integracji"),
    ):
        value = getattr(extra, key, None)
        if value is not None:
            embed.add_field(name=label, value=clean(value, 200))
    if name.startswith("overwrite_") and getattr(extra, "id", None):
        embed.add_field(name="Nadpisanie dotyczy", value=identify(extra))
    if entry.reason:
        embed.add_field(name="Powód", value=clean(entry.reason, 500), inline=False)
    add_changes(embed, name, before, after)
    return embed, channel_id


def member_embed(title, member, *, colour, timestamp=None):
    embed = card("Logi serwera", title=title, colour=colour, timestamp=timestamp or discord.utils.utcnow())
    embed.add_field(name="Użytkownik", value=identify(member, kind="user"))
    embed.set_footer(text="Członkowie serwera")
    return embed


class ModerationEvents:
    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry):
        if not self.enabled(entry.guild.id):
            return
        seen = getattr(self, "_seen_audit_entries", None)
        if seen is None:
            seen = self._seen_audit_entries = OrderedDict()
        if entry.id in seen:
            return
        seen[entry.id] = None
        if len(seen) > MAX_SEEN_ENTRIES:
            seen.popitem(last=False)
        embed, channel_id = moderation_embed(entry)
        await self.emit(entry.guild, embed, source_id=channel_id)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if not self.enabled(member.guild.id):
            return
        embed = member_embed("👋 Dołączono do serwera", member, colour=SUCCESS, timestamp=member.joined_at)
        embed.add_field(name="Konto od", value=discord.utils.format_dt(member.created_at, "F"))
        if member.bot:
            embed.add_field(name="Typ konta", value="Bot")
        await self.emit(member.guild, embed)

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent):
        if not self.enabled(payload.guild_id):
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        embed = member_embed("🚪 Zakończono członkostwo", payload.user, colour=MUTED)
        joined_at = getattr(payload.user, "joined_at", None)
        if joined_at:
            embed.add_field(name="Na serwerze od", value=discord.utils.format_dt(joined_at, "F"))
        await self.emit(guild, embed)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if not self.enabled(after.guild.id):
            return
        if before.premium_since == after.premium_since:
            return
        title = "💎 Rozpoczęto wspieranie serwera" if after.premium_since else "💎 Zakończono wspieranie serwera"
        embed = member_embed(title, after, colour=ACCENT)
        if after.premium_since:
            embed.add_field(name="Wsparcie od", value=discord.utils.format_dt(after.premium_since, "F"))
        await self.emit(after.guild, embed)

    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User):
        changes = []
        for name, label in (("name", "Nazwa konta"), ("global_name", "Nazwa wyświetlana")):
            old, new = getattr(before, name), getattr(after, name)
            if old != new:
                changes.append((label, f"{format_value(old)} → {format_value(new)}"))
        if before.avatar != after.avatar:
            changes.append(("Awatar", "Zmieniono grafikę"))
        if not changes:
            return
        for guild in self.bot.guilds:
            if guild.get_member(after.id) is None or not self.enabled(guild.id):
                continue
            embed = member_embed("👤 Zmieniono profil użytkownika", after, colour=ACCENT)
            for label, value in changes:
                embed.add_field(name=label, value=value, inline=False)
            await self.emit(guild, embed)
