"""Permissions for temporary voice rooms, derived from an immutable baseline."""
from collections.abc import Mapping

import discord

from utils.common import UserError


BOT_PERMISSIONS = {
    "view_channel": True, "connect": True, "speak": True,
    "send_messages": True, "embed_links": True, "read_message_history": True,
    "manage_channels": True, "manage_roles": True, "move_members": True,
}
OWNER_PERMISSIONS = {
    "view_channel": True, "connect": True, "speak": True,
    "send_messages": True, "read_message_history": True,
    # Use the authenticated panel rather than granting native room administration.
    "manage_channels": False, "manage_roles": False, "move_members": False,
}
INVITE_PERMISSIONS = {
    "view_channel": True, "connect": True,
    "speak": True, "send_messages": True, "read_message_history": True,
}
PERMISSION_LABELS = {
    "view_channel": "Wyświetlanie kanału", "connect": "Łączenie",
    "send_messages": "Wysyłanie wiadomości", "embed_links": "Osadzanie linków",
    "read_message_history": "Czytanie historii wiadomości",
    "manage_channels": "Zarządzanie kanałami", "manage_roles": "Zarządzanie uprawnieniami",
    "move_members": "Przenoszenie członków",
}


def is_role(target):
    model = getattr(target, "type", None)
    return isinstance(target, discord.Role) or (isinstance(model, type) and issubclass(model, discord.Role))


def clone_overwrite(overwrite):
    return discord.PermissionOverwrite.from_pair(*overwrite.pair())


def serialize_overwrites(overwrites):
    """Keep uncached member overwrites; never depend on privileged member intent."""
    return [
        {"type": "role" if is_role(target) else "member", "id": int(target.id),
         "allow": allow.value, "deny": deny.value}
        for target, overwrite in overwrites.items()
        for allow, deny in [overwrite.pair()]
    ]


def deserialize_overwrites(guild, data):
    result = {}
    for row in data:
        kind, target_id = row["type"], int(row["id"])
        if kind == "role":
            # All existing roles are cached even without the members intent.
            target = guild.get_role(target_id)
            if target is None:
                continue
        elif kind == "member":
            target = guild.get_member(target_id) or discord.Object(id=target_id, type=discord.Member)
        else:
            raise ValueError("Nieprawidłowy rodzaj reguły uprawnień.")
        result[target] = discord.PermissionOverwrite.from_pair(
            discord.Permissions(int(row["allow"])), discord.Permissions(int(row["deny"])),
        )
    return result


def _member_target(guild, member_id, owner, me):
    if member_id == owner.id:
        return owner
    if member_id == me.id:
        return me
    return guild.get_member(member_id) or discord.Object(id=member_id, type=discord.Member)


def _admin(target):
    permissions = getattr(target, "permissions", None) if is_role(target) else getattr(target, "guild_permissions", None)
    return bool(permissions and permissions.administrator)


def build_overwrites(category_or_baseline, owner, me, *, locked=False, hidden=False, access=None):
    """Restore baseline on unlock/show; avoid role/member allow bypasses on lock.

    Administrator is a Discord-wide bypass and is deliberately not represented
    as a security guarantee. Explicit invitations can see and join a locked room.
    """
    guild = owner.guild
    if me.guild.id != guild.id:
        raise UserError("Właściciel i bot muszą należeć do tego samego serwera.")
    if isinstance(category_or_baseline, Mapping):
        baseline = category_or_baseline
    elif category_or_baseline is None:
        baseline = {}
    else:
        if category_or_baseline.guild.id != guild.id:
            raise UserError("Kategoria należy do innego serwera.")
        baseline = category_or_baseline.overwrites
    result = {}
    for target, overwrite in baseline.items():
        if is_role(target):
            canonical = guild.get_role(target.id)
            if canonical is None:
                continue
        else:
            canonical = _member_target(guild, target.id, owner, me)
        result[canonical] = clone_overwrite(overwrite)
    everyone = guild.default_role
    result.setdefault(everyone, discord.PermissionOverwrite())
    # A role allow is combined after @everyone's deny. A member allow is then
    # applied after roles, so normalize both kinds while the room is closed.
    for target, overwrite in result.items():
        if target.id in {owner.id, me.id} or _admin(target):
            continue
        if locked:
            overwrite.connect = False
        if hidden:
            overwrite.view_channel = False
    for raw_id, mode in (access or {}).items():
        member_id = int(raw_id)
        if member_id <= 0 or mode not in {"allow", "block"}:
            raise UserError("Nieprawidłowa reguła dostępu do kanału.")
        if member_id in {owner.id, me.id}:
            continue
        target = _member_target(guild, member_id, owner, me)
        overwrite = result.setdefault(target, discord.PermissionOverwrite())
        if mode == "allow":
            overwrite.update(**INVITE_PERMISSIONS)
        else:
            overwrite.update(view_channel=False, connect=False)
    result.setdefault(owner, discord.PermissionOverwrite()).update(**OWNER_PERMISSIONS)
    result.setdefault(me, discord.PermissionOverwrite()).update(**BOT_PERMISSIONS)
    if len(result) > 100:
        raise UserError("Kanał ma zbyt wiele indywidualnych reguł dostępu. Usuń część zaproszeń lub blokad.")
    return result


def preflight(hub, category, me):
    """Validate the source channel, destination category and bot permissions."""
    if not isinstance(hub, discord.VoiceChannel) or hub.type != discord.ChannelType.voice:
        raise UserError("Wybierz zwykły kanał głosowy jako kanał tworzenia pokojów.")
    guild = hub.guild
    if me is None or me.guild.id != guild.id:
        raise UserError("Nie udało się sprawdzić uprawnień bota na tym serwerze.")
    if getattr(guild, "afk_channel", None) is not None and guild.afk_channel.id == hub.id:
        raise UserError("Kanał AFK nie może służyć do tworzenia pokojów.")
    if category is not None and (
        not isinstance(category, discord.CategoryChannel) or category.guild.id != guild.id
    ):
        raise UserError("Wybierz kategorię z tego samego serwera.")
    locations = [("kanale tworzenia", hub.permissions_for(me)),
                 ("kategorii pokojów", category.permissions_for(me) if category else me.guild_permissions)]
    for label, permissions in locations:
        missing = [title for key, title in PERMISSION_LABELS.items() if not getattr(permissions, key)]
        if missing:
            raise UserError(f"Bot potrzebuje na {label} uprawnień: {', '.join(missing)}.")


validate_configuration = preflight


def validate_target(channel, actor, target, action):
    """Target checks supplement owner/admin checks performed by the service."""
    guild = channel.guild
    if target is None or getattr(getattr(target, "guild", None), "id", None) != guild.id:
        raise UserError("Wybierz członka tego samego serwera.")
    if getattr(target, "bot", False):
        raise UserError("Ta akcja nie jest dostępna dla kont botów.")
    if target.id == actor.id:
        raise UserError("Wybierz inną osobę niż siebie.")
    if action not in {"allow", "block", "kick", "transfer"}:
        raise UserError("Ta akcja zarządzania uczestnikiem jest niedostępna.")
    if action in {"block", "kick"} and (target.id == guild.owner_id or _admin(target)):
        raise UserError("Nie można blokować ani wyrzucać administratora lub właściciela serwera.")
    if action in {"kick", "transfer"}:
        current = getattr(getattr(target, "voice", None), "channel", None)
        if current is None or current.id != channel.id:
            raise UserError("Wybrana osoba musi znajdować się na tym kanale głosowym.")
