"""Join-to-create lifecycle and owner actions; the bot never joins voice itself."""
import asyncio
from contextlib import suppress
import logging
import re
import time
from weakref import WeakValueDictionary

import aiohttp
import discord

from utils.common import UserError, admin, log_error
from .temp_voice_policy import build_overwrites, deserialize_overwrites, preflight, serialize_overwrites, validate_target
from .temp_voice_store import TempVoiceStore


LOG = logging.getLogger("discordbot.temp_voice")
NETWORK_ERRORS = (discord.HTTPException, OSError, TimeoutError, aiohttp.ClientError)


def safe_name(value):
    value = " ".join(re.sub(r"[\x00-\x1f\x7f]", "", str(value)).split()).strip()
    if not value:
        raise UserError("Nazwa kanału nie może być pusta.")
    if len(value) > 100:
        raise UserError("Nazwa kanału może mieć najwyżej 100 znaków.")
    return value


class TempVoiceService:
    def __init__(self, bot):
        self.bot = bot
        self.store = TempVoiceStore(bot.db)
        self.publish_panel = None
        self.locks = WeakValueDictionary()
        self.closing = False
        self.tasks = set()
        self.recovery_running = False
        self.rename_at = {}
        self.notice_at = {}
        self.panel_failure_notice = {}

    def lock(self, guild_id):
        return self.locks.setdefault(guild_id, asyncio.Lock())

    async def close(self):
        self.closing = True
        current = asyncio.current_task()
        pending = tuple(task for task in self.tasks if task is not current)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def configure(self, guild, hub, category=None, enabled=True, limit=0, private=False):
        if self.closing:
            raise UserError("Moduł pokoi jest wyłączany. Spróbuj ponownie za chwilę.")
        previous = self.store.settings(guild.id)
        if not enabled:
            return self.store.configure(guild.id, hub.id if hub else previous["hub_id"],
                                        category.id if category else previous["category_id"], False, limit, private)
        if hub is None:
            hub = guild.get_channel(previous["hub_id"]) if previous["hub_id"] else None
        category = category or getattr(hub, "category", None)
        if hub is None:
            raise UserError("Wybierz zwykły kanał głosowy, po wejściu na który bot ma tworzyć pokoje.")
        preflight(hub, category, guild.me)
        if self.store.room(hub.id):
            raise UserError("Kanał wejściowy nie może być tymczasowym pokojem gracza.")
        return self.store.configure(guild.id, hub.id, category.id if category else None, enabled, limit, private)

    async def _member(self, guild, user_id):
        member = guild.get_member(user_id)
        if member is not None:
            return member
        try:
            async with asyncio.timeout(10):
                return await guild.fetch_member(user_id)
        except discord.NotFound:
            return None

    @staticmethod
    async def _edit(channel, **kwargs):
        async with asyncio.timeout(12):
            return await channel.edit(**kwargs) or channel

    @staticmethod
    async def _move(member, channel, **kwargs):
        async with asyncio.timeout(10):
            await member.move_to(channel, **kwargs)

    def _overwrites(self, guild, room, owner):
        baseline = deserialize_overwrites(guild, room["baseline"])
        return build_overwrites(baseline, owner, guild.me, locked=room["locked"], hidden=room["hidden"], access=room["access"])

    async def _publish(self, channel, room):
        if self.publish_panel is None or self.closing:
            return
        try:
            async with asyncio.timeout(12):
                result = await self.publish_panel(channel, room)
            panel_id = result if type(result) is int else getattr(result, "id", None)
            if panel_id is not None:
                self.store.set_panel(channel.id, panel_id)
            self.panel_failure_notice.pop(room["id"], None)
        except NETWORK_ERRORS as error:
            log_error(LOG, "Nie udało się odświeżyć panelu pokoju", error)
            if self.panel_failure_notice.get(room["id"], 0) <= time.monotonic():
                self.panel_failure_notice[room["id"]] = time.monotonic() + 600
                with suppress(*NETWORK_ERRORS):
                    owner = await self._member(channel.guild, room["owner_id"])
                    if owner:
                        await self._notice(owner, "Twój pokój został utworzony, ale panel na jego czacie nie jest dostępny. Administrator powinien sprawdzić uprawnienia bota do wysyłania wiadomości, osadzania linków i historii kanału.")

    async def _notice(self, member, content):
        key = (member.guild.id, member.id)
        if self.notice_at.get(key, 0) > time.monotonic():
            return
        self.notice_at[key] = time.monotonic() + 30
        try:
            async with asyncio.timeout(5):
                await member.send(content, allowed_mentions=discord.AllowedMentions.none())
        except NETWORK_ERRORS:
            pass

    async def handle_voice(self, member, before, after):
        if self.closing:
            return
        old = getattr(before, "channel", None)
        new = getattr(after, "channel", None)
        if getattr(old, "id", None) == getattr(new, "id", None):
            return
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            async with self.lock(member.guild.id):
                if self.closing:
                    return
                if old and (room := self.store.room(old.id)):
                    await self._maintain(member.guild, room, old)
                settings = self.store.settings(member.guild.id)
                if new and not member.bot and settings["enabled"] and new.id == settings["hub_id"]:
                    try:
                        await self._create(member, new, settings)
                    except UserError as error:
                        LOG.warning("voice.create.rejected guild=%s user=%s reason=%s", member.guild.id, member.id, str(error))
                        await self._notice(member, str(error))
                    except NETWORK_ERRORS as error:
                        log_error(LOG, "Nie udało się utworzyć pokoju głosowego", error)
                        await self._notice(member, "Nie udało się utworzyć pokoju. Administrator powinien sprawdzić uprawnienia bota i kategorię kanałów.")
        finally:
            self.tasks.discard(task)

    async def _find_channel(self, guild, channel_id):
        if channel := guild.get_channel(channel_id):
            if channel.guild.id != guild.id:
                raise UserError("Kanał należy do innego serwera.")
            return channel
        try:
            async with asyncio.timeout(10):
                channel = await guild.fetch_channel(channel_id)
            if getattr(channel.guild, "id", None) != guild.id:
                raise UserError("Kanał należy do innego serwera.")
            return channel
        except discord.NotFound:
            return None

    async def _create(self, member, hub, settings):
        if getattr(getattr(member, "voice", None), "channel", None) is None or member.voice.channel.id != hub.id:
            return
        guild = member.guild
        category = guild.get_channel(settings["category_id"]) if settings["category_id"] else None
        if settings["category_id"] and category is None:
            raise UserError("Kategoria nowych pokoi już nie istnieje. Administrator musi ponownie ustawić `/config voice`.")
        preflight(hub, category, guild.me)
        existing = self.store.by_owner(guild.id, member.id)
        if existing:
            if existing["channel_id"]:
                channel = await self._find_channel(guild, existing["channel_id"])
                if channel is not None:
                    await self._move(member, channel, reason="Powrót do własnego pokoju")
                    await self._publish(channel, existing)
                    return
            elif existing["status"] == "creating":
                raise UserError("Twój pokój jest jeszcze przygotowywany. Spróbuj ponownie za chwilę.")
            self.store.remove(existing["id"])
        baseline = serialize_overwrites(category.overwrites if category else {})
        room = self.store.reserve(guild.id, member.id, category.id if category else None,
                                  safe_name(member.display_name)[:65], baseline,
                                  limit=settings["user_limit"], private=settings["private"])
        channel = None
        LOG.info("voice.create.start guild=%s owner=%s room=%s", guild.id, member.id, room["id"])
        try:
            async with asyncio.timeout(20):
                channel = await guild.create_voice_channel(room["expected_name"], category=category,
                    overwrites=self._overwrites(guild, room, member), user_limit=room["user_limit"],
                    reason=f"Pokój tymczasowy użytkownika {member.id}")
            # Save the returned channel before any other network request.
            room = self.store.activate(room["id"], channel.id)
            current = getattr(getattr(member, "voice", None), "channel", None)
            if self.closing or current is None or current.id != hub.id:
                await self._delete_if_empty(room, channel)
                return
            await self._move(member, channel, reason="Przeniesienie do własnego pokoju")
            await self._publish(channel, room)
            LOG.info("voice.create guild=%s channel=%s owner=%s", guild.id, channel.id, member.id)
        except BaseException as error:
            if channel is None:
                # Unknown HTTP outcome is retained briefly for exact-name orphan recovery.
                if not isinstance(error, (TimeoutError, asyncio.CancelledError, OSError, aiohttp.ClientError)):
                    self.store.remove(room["id"])
            else:
                with suppress(*NETWORK_ERRORS):
                    await self._delete_if_empty(self.store.get(room["id"]) or room, channel)
            raise

    async def _delete_if_empty(self, room, channel):
        if channel.members:
            return False
        await self._delete(room, channel)
        return True

    async def _delete(self, room, channel, *, force=False):
        current = self.store.get(room["id"])
        if current is None or current["channel_id"] != channel.id or current["guild_id"] != channel.guild.id:
            return
        if not force and channel.members:
            return
        self.store.update(room["id"], status="deleting")
        try:
            async with asyncio.timeout(10):
                await channel.delete(reason="Usunięcie tymczasowego pokoju")
        except discord.NotFound:
            pass
        self.store.remove(room["id"])
        LOG.info("voice.delete guild=%s channel=%s", room["guild_id"], channel.id)

    async def _transfer(self, guild, room, channel, target):
        if self.store.by_owner(guild.id, target.id) and target.id != room["owner_id"]:
            raise UserError("Ta osoba ma już swój tymczasowy pokój.")
        access = dict(room["access"])
        access.pop(str(room["owner_id"]), None)
        access.pop(str(target.id), None)
        desired = dict(room, owner_id=target.id, access=access)
        channel = await self._edit(channel, overwrites=self._overwrites(guild, desired, target), reason="Zmiana właściciela pokoju")
        updated = self.store.update(room["id"], owner_id=target.id, access=access)
        LOG.info("voice.transfer guild=%s channel=%s owner=%s", guild.id, channel.id, target.id)
        return updated

    async def _maintain(self, guild, room, channel):
        if room["guild_id"] != guild.id or channel.guild.id != guild.id:
            raise UserError("Pokój należy do innego serwera.")
        if not channel.members:
            await self._delete(room, channel)
            return
        if room["status"] == "deleting":
            # A member arrived while deletion failed. Preserve the occupied room.
            room = self.store.update(room["id"], status="active")
        if not any(member.id == room["owner_id"] for member in channel.members):
            choices = [member for member in channel.members if not member.bot
                       and (not self.store.by_owner(guild.id, member.id) or member.id == room["owner_id"])]
            if choices:
                room = await self._transfer(guild, room, channel, min(choices, key=lambda member: member.id))
        owner = await self._member(guild, room["owner_id"])
        if owner:
            desired_overwrites = self._overwrites(guild, room, owner)
            normalize = lambda rows: sorted((row["type"], row["id"], row["allow"], row["deny"]) for row in rows)
            changes = {}
            if normalize(serialize_overwrites(channel.overwrites)) != normalize(serialize_overwrites(desired_overwrites)):
                changes["overwrites"] = desired_overwrites
            if channel.name != room["name"]:
                changes["name"] = room["name"]
            if channel.user_limit != room["user_limit"]:
                changes["user_limit"] = room["user_limit"]
            if changes:
                channel = await self._edit(channel, **changes, reason="Odtworzenie zapisanych ustawień pokoju")
        await self._publish(channel, room)

    def context(self, interaction, *, channel_id=None, panel_id=None):
        if self.closing:
            raise UserError("Moduł pokoi jest wyłączany. Spróbuj ponownie za chwilę.")
        actual_channel = getattr(interaction, "channel_id", None) or getattr(getattr(interaction, "channel", None), "id", None)
        channel_id = channel_id or actual_channel
        if interaction.guild_id is None or channel_id != actual_channel:
            raise UserError("Otwórz panel na czacie swojego kanału głosowego.")
        room = self.store.room(channel_id)
        if room is None or room["guild_id"] != interaction.guild_id or room["status"] != "active":
            raise UserError("Ten kanał nie jest aktywnym pokojem utworzonym przez bota.")
        channel = interaction.guild.get_channel(channel_id)
        if channel is None or channel.guild.id != interaction.guild_id:
            raise UserError("Ten pokój już nie istnieje.")
        source_panel = panel_id if panel_id is not None else getattr(getattr(interaction, "message", None), "id", None)
        if source_panel is not None and source_panel != room["panel_id"]:
            raise UserError("Ten panel jest nieaktualny. Użyj panelu na czacie swojego kanału.")
        if interaction.user.id != room["owner_id"] and not admin(interaction):
            raise UserError("Tym kanałem zarządza jego właściciel lub administrator.")
        return room, channel

    async def action(self, interaction, action, value=None, *, channel_id=None, panel_id=None):
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            async with self.lock(interaction.guild_id):
                room, channel = self.context(interaction, channel_id=channel_id, panel_id=panel_id)
                guild = interaction.guild
                if action == "refresh":
                    await self._publish(channel, room)
                    return room
                if action == "delete":
                    await self._delete(room, channel, force=True)
                    return None
                changes = {}
                if action == "rename":
                    name = safe_name(value)
                    previous = self.rename_at.get(channel.id, 0)
                    if previous > time.monotonic():
                        raise UserError("Nazwę kanału można zmienić ponownie po 30 sekundach.")
                    channel = await self._edit(channel, name=name, reason=f"Zmiana nazwy przez {interaction.user.id}")
                    self.rename_at[channel.id] = time.monotonic() + 30
                    changes["name"] = name
                elif action == "limit":
                    if type(value) is not int or not 0 <= value <= 99:
                        raise UserError("Limit osób musi mieć wartość od 0 do 99. Zero oznacza brak limitu.")
                    channel = await self._edit(channel, user_limit=value, reason=f"Limit pokoju ustawiony przez {interaction.user.id}")
                    changes["user_limit"] = value
                elif action in {"lock", "set_lock", "hide", "set_hidden", "allow", "block", "unblock"}:
                    key = "locked" if action in {"lock", "set_lock"} else "hidden"
                    if action in {"lock", "set_lock", "hide", "set_hidden"}:
                        if type(value) is not bool:
                            raise UserError("Nieprawidłowy stan dostępu do kanału.")
                        changes[key] = value
                    else:
                        validate_target(channel, interaction.user, value, "allow" if action == "unblock" else action)
                        access = dict(room["access"])
                        if action == "unblock":
                            access.pop(str(value.id), None)
                        else:
                            access[str(value.id)] = action
                        changes["access"] = access
                    owner = await self._member(guild, room["owner_id"])
                    if owner is None:
                        raise UserError("Właściciel opuścił serwer. Administrator może przekazać pokój obecnemu uczestnikowi.")
                    desired = dict(room, **changes)
                    channel = await self._edit(channel, overwrites=self._overwrites(guild, desired, owner), reason=f"Dostęp do pokoju zmieniony przez {interaction.user.id}")
                    # A failed disconnect must not forget an already applied block.
                    room = self.store.update(room["id"], **changes)
                    changes.clear()
                    if action == "block" and getattr(getattr(value, "voice", None), "channel", None) == channel:
                        await self._move(value, None, reason="Blokada dostępu do tymczasowego pokoju")
                elif action in {"kick", "transfer"}:
                    validate_target(channel, interaction.user, value, action)
                    if action == "kick":
                        await self._move(value, None, reason=f"Usunięcie z pokoju przez {interaction.user.id}")
                    else:
                        room = await self._transfer(guild, room, channel, value)
                else:
                    raise UserError("Nieznana operacja panelu kanału.")
                if changes:
                    room = self.store.update(room["id"], **changes)
                await self._publish(channel, room)
                LOG.info("voice.action guild=%s channel=%s actor=%s action=%s", guild.id, channel.id, interaction.user.id, action)
                return room
        finally:
            self.tasks.discard(task)

    async def handle_channel_delete(self, channel):
        if self.closing:
            return
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            async with self.lock(channel.guild.id):
                if self.closing:
                    return
                if room := self.store.room(channel.id):
                    if room["guild_id"] == channel.guild.id:
                        self.store.remove(room["id"])
                settings = self.store.settings(channel.guild.id)
                if settings["hub_id"] == channel.id:
                    self.store.configure(channel.guild.id, None, settings["category_id"], False,
                                         settings["user_limit"], settings["private"])
        finally:
            self.tasks.discard(task)

    async def recover(self):
        if self.closing or self.recovery_running:
            return
        self.recovery_running = True
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            for initial in self.store.rooms():
                if self.closing:
                    return
                guild = self.bot.get_guild(initial["guild_id"])
                if guild is None:
                    continue
                async with self.lock(guild.id):
                    room = self.store.get(initial["id"])
                    if room is None:
                        continue
                    try:
                        if room["channel_id"]:
                            channel = await self._find_channel(guild, room["channel_id"])
                            if channel is None:
                                self.store.remove(room["id"])
                                continue
                        else:
                            # Exact reservation marker plus bot/owner overwrites
                            # distinguish a crash orphan from unrelated channels.
                            matches = [channel for channel in guild.voice_channels
                                if channel.name == room["expected_name"]
                                and getattr(channel, "category_id", None) == room["category_id"]
                                and any(target.id == guild.me.id for target in channel.overwrites)
                                and any(target.id == room["owner_id"] for target in channel.overwrites)]
                            if not matches:
                                if time.time() - room["created_at"] > 60:
                                    self.store.remove(room["id"])
                                continue
                            if len(matches) != 1:
                                LOG.warning("voice.recover.ambiguous guild=%s room=%s", guild.id, room["id"])
                                continue
                            channel = matches[0]
                            room = self.store.activate(room["id"], channel.id)
                        await self._maintain(guild, room, channel)
                    except (UserError, *NETWORK_ERRORS) as error:
                        log_error(LOG, "Nie udało się odtworzyć tymczasowego pokoju", error)
        finally:
            self.tasks.discard(task)
            self.recovery_running = False
