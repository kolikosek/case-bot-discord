"""Role effects for saved warnings and ratings, recoverable after restart."""
import asyncio
import logging
from weakref import WeakValueDictionary

import aiohttp
import discord
from discord.ext import commands, tasks

from utils.common import UserError, log_error
from .discipline_store import DisciplineStore


LOG = logging.getLogger("discordbot.discipline")
TIMEOUT = 8


def validate_role(guild, role, *, actor=None):
    if role is None or role.guild.id != guild.id or role.is_default() or role.managed:
        raise UserError("Wybierz zwykłe rangi tego serwera, bez @everyone i rang integracji.")
    if role.permissions.administrator:
        raise UserError("Drabinka i rangi ocen nie mogą mieć uprawnienia Administrator.")
    if guild.me is None or not guild.me.guild_permissions.manage_roles:
        raise UserError("Bot potrzebuje uprawnienia Zarządzanie rolami.")
    if role >= guild.me.top_role:
        raise UserError("Przenieś rolę bota powyżej wszystkich wskazanych rang.")
    if actor is not None and actor.id != guild.owner_id and role >= actor.top_role:
        raise UserError("Możesz konfigurować tylko rangi poniżej swojej najwyższej roli.")
    return role


class Discipline(commands.Cog):
    def __init__(self, bot):
        self.bot, self.store = bot, DisciplineStore(bot.db)
        self.locks = WeakValueDictionary()
        self.jobs, self.closing = set(), False

    def lock(self, guild_id, user_id):
        return self.locks.setdefault((guild_id, user_id), asyncio.Lock())

    def validate_configuration(self, guild, *, warn_roles=None, minus_roles=None, plus_roles=None, rank_roles=None, actor=None, role_lookup=None):
        settings = self.store.settings(guild.id)
        supplied = dict(warn_roles=warn_roles, minus_roles=minus_roles, plus_roles=plus_roles, rank_roles=rank_roles)
        groups = {key: list(settings[key] if value is None else value) for key, value in supplied.items()}
        for key, ids in groups.items():
            valid_length = len(ids) == 2 if key != "rank_roles" else 2 <= len(ids) <= 25
            if not valid_length:
                raise UserError("Wybierz po dwie rangi warnów, minusów i plusów oraz co najmniej dwie rangi drabinki.")
        combined = sum(groups.values(), [])
        if len(combined) != len(set(combined)):
            raise UserError("Rangi warnów, ocen i drabinki muszą być różne.")
        lookup = role_lookup or guild.get_role
        for role_id in combined:
            validate_role(guild, lookup(role_id), actor=actor)
        groups["rank_roles"] = [role.id for role in sorted((lookup(value) for value in groups["rank_roles"]), reverse=True)]
        return groups

    async def configure(self, guild, actor, *, warn_roles, minus_roles, plus_roles, rank_roles, enabled=True):
        if self.closing:
            raise UserError("System rang jest wyłączany.")
        if actor.id != guild.owner_id and not actor.guild_permissions.administrator:
            raise UserError("System rang konfiguruje administrator.")
        groups = dict(warn_roles=list(warn_roles), minus_roles=list(minus_roles), plus_roles=list(plus_roles), rank_roles=list(rank_roles))
        if enabled:
            lookup = guild.get_role
            if any(lookup(value) is None for value in sum(groups.values(), [])):
                async with asyncio.timeout(TIMEOUT):
                    roles = await guild.fetch_roles()
                mapping = {role.id: role for role in roles}
                lookup = mapping.get
            groups = self.validate_configuration(guild, **groups, actor=actor, role_lookup=lookup)
        return self.store.configure(guild.id, **groups, enabled=enabled)

    async def cog_load(self):
        self.recover.start()

    async def cog_unload(self):
        self.closing = True
        worker = self.recover.get_task()
        self.recover.cancel()
        if worker:
            await asyncio.gather(worker, return_exceptions=True)
        running = [task for task in self.jobs if task is not asyncio.current_task()]
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)

    async def record(self, guild, user_id, event_key, kind, reason, actor_id, *, guard=None):
        if self.closing:
            raise UserError("System rang jest wyłączany.")
        async with self.lock(guild.id, user_id):
            if guard is not None and not guard():
                return None
            self.validate_configuration(guild)
            result = self.store.record(guild.id, user_id, event_key, kind, reason, actor_id)
            await self._sync_locked(guild, user_id)
            return self.store.event(guild.id, event_key) or result

    async def sync_member(self, guild, user_id):
        if self.closing:
            return False
        async with self.lock(guild.id, user_id):
            return await self._sync_locked(guild, user_id)

    async def _fetch_member(self, guild, user_id):
        async with asyncio.timeout(TIMEOUT):
            return await guild.fetch_member(user_id)

    async def _change(self, member, method, roles, reason):
        if roles:
            async with asyncio.timeout(TIMEOUT):
                await getattr(member, method)(*roles, reason=reason, atomic=True)

    def _same_configuration(self, guild_id, settings):
        if self.store.settings(guild_id) != settings:
            raise UserError("Konfiguracja rang zmieniła się podczas synchronizacji. Bot sprawdzi ją ponownie.")

    async def _sync_locked(self, guild, user_id):
        task = asyncio.current_task()
        self.jobs.add(task)
        try:
            state = self.store.state(guild.id, user_id)
            settings = self.store.settings(guild.id)
            if not settings["enabled"] or not state["dirty"]:
                return not state["dirty"]
            try:
                async with asyncio.timeout(TIMEOUT):
                    fresh_roles = await guild.fetch_roles()
                self._same_configuration(guild.id, settings)
                role_map = {role.id: role for role in fresh_roles}
                groups = self.validate_configuration(guild, role_lookup=role_map.get)
                member = await self._fetch_member(guild, user_id)
                self._same_configuration(guild.id, settings)
                if member.bot or member.id == guild.owner_id:
                    self.store.skipped(guild.id, user_id, "Bot lub właściciel serwera nie podlega automatycznej zmianie rang.")
                    return False
                if member.top_role >= guild.me.top_role:
                    raise UserError("Najwyższa rola członka jest na poziomie roli bota lub wyżej.")
                pending_error = None
                for move in self.store.moves(guild.id, user_id)[:10]:
                    if move["status"] == "blocked" and move["target_role_id"] is not None:
                        pending_error = move["error"]
                        break
                    if move["target_role_id"] is None:
                        member = await self._fetch_member(guild, user_id)
                        self._same_configuration(guild.id, settings)
                        owned = {role.id for role in member.roles}
                        index = next((index for index, role_id in enumerate(groups["rank_roles"]) if role_id in owned), None)
                        target_index = None if index is None else index + move["direction"]
                        if index is None:
                            pending_error = "Członek nie ma rangi z drabinki."
                            self.store.block_move(move["id"], pending_error)
                            break
                        if not 0 <= target_index < len(groups["rank_roles"]):
                            boundary = ("Osiągnięto górną granicę drabinki; brak bezpiecznej rangi do awansu." if move["direction"] < 0 else
                                        "Osiągnięto dolną granicę drabinki; brak rangi do degradacji.")
                            self.store.move_boundary(move["id"], boundary)
                            continue
                        move["old_role_id"], move["target_role_id"] = groups["rank_roles"][index], groups["rank_roles"][target_index]
                        self.store.plan(move["id"], move["old_role_id"], move["target_role_id"])
                    if move["old_role_id"] not in groups["rank_roles"] or move["target_role_id"] not in groups["rank_roles"]:
                        raise UserError("Zapisana zmiana rangi nie należy do bieżącej drabinki. Sprawdź konfigurację.")
                    old = validate_role(guild, role_map.get(move["old_role_id"]))
                    target = validate_role(guild, role_map.get(move["target_role_id"]))
                    if (move["direction"] < 0 and not target > old) or (move["direction"] > 0 and not target < old):
                        raise UserError("Kolejność rang zmieniła się poza systemem. Zapisana zmiana wymaga sprawdzenia.")
                    member = await self._fetch_member(guild, user_id)
                    self._same_configuration(guild.id, settings)
                    owned = {role.id for role in member.roles}
                    if target.id not in owned:
                        if old.id not in owned:
                            raise UserError("Ranga członka zmieniła się poza systemem. Zapisana zmiana wymaga sprawdzenia.")
                        validate_role(guild, role_map.get(target.id))
                        await self._change(member, "add_roles", [target], f"Oceny i odczyt: zdarzenie #{move['event_id']}")
                    if old.id in owned:
                        self._same_configuration(guild.id, settings)
                        validate_role(guild, role_map.get(old.id))
                        await self._change(member, "remove_roles", [old], f"Oceny i odczyt: zdarzenie #{move['event_id']}")
                    self.store.move_done(move["id"])
                member = await self._fetch_member(guild, user_id)
                self._same_configuration(guild.id, settings)
                owned = {role.id for role in member.roles}
                desired = set()
                for counter, role_group in (("warns", "warn_roles"), ("minuses", "minus_roles"), ("pluses", "plus_roles")):
                    if state[counter]:
                        desired.add(groups[role_group][state[counter] - 1])
                tier_ids = set(sum((groups[key] for key in ("warn_roles", "minus_roles", "plus_roles")), [])) | set(settings["retired_roles"])
                add = [validate_role(guild, role_map.get(role_id)) for role_id in desired - owned]
                remove = [validate_role(guild, role_map.get(role_id)) for role_id in (tier_ids & owned) - desired]
                await self._change(member, "add_roles", add, "Synchronizacja rang warnów, plusów i minusów")
                await self._change(member, "remove_roles", remove, "Synchronizacja rang warnów, plusów i minusów")
                self._same_configuration(guild.id, settings)
                if pending_error or self.store.moves(guild.id, user_id):
                    self.store.failed(guild.id, user_id, pending_error or "Pozostały zapisane zmiany rang.", delay=60)
                    return False
                self.store.applied(guild.id, user_id, state["version"])
                return True
            except discord.NotFound:
                self.store.skipped(guild.id, user_id, "Członek nie jest już na serwerze.")
                return False
            except (UserError, discord.HTTPException, OSError, TimeoutError, aiohttp.ClientError) as error:
                message = str(error) if isinstance(error, UserError) else f"Discord nie potwierdził zmiany ról ({type(error).__name__})."
                self.store.failed(guild.id, user_id, message)
                log_error(LOG, "Zmiana rang oczekuje na ponowne sprawdzenie", error)
                return False
        finally:
            self.jobs.discard(task)

    @tasks.loop(seconds=60)
    async def recover(self):
        if self.closing:
            return
        for member in self.store.pending():
            guild = self.bot.get_guild(member["guild_id"])
            if guild:
                try:
                    await self.sync_member(guild, member["user_id"])
                except Exception as error:
                    log_error(LOG, "Nie udało się odzyskać zmiany rang", error)

    @recover.before_loop
    async def wait_ready(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(Discipline(bot))
