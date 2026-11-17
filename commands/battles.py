"""Persistent public battle lobbies and private result pages."""
from __future__ import annotations

import asyncio
from collections import Counter
import logging
from weakref import WeakValueDictionary

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.common import SafeView, UserError, admin, defer, log_error, reply, require_module
from utils.style import ACCENT, SUCCESS, WARNING, MUTED, card
from .battle_store import BattleStore, FORMATS, MODES, MODE_RULES, RUSH_MODES, JACKPOT_MODES, parse_cases
from .case_catalog import CASES, get_case
from .game_animation import animate_frames
from .game_reels import battle_frames


LOG = logging.getLogger("discordbot.battles")
NO_MENTIONS = discord.AllowedMentions.none()
STATES = {"waiting": "🟢 Zapisy otwarte", "finished": "🏆 Rozstrzygnięta", "cancelled": "⚪ Anulowana", "expired": "⌛ Czas zapisów minął"}


def money(value):
    return f"{value:,}".replace(",", " ") + " 🪙"


def safe(value, limit=100):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(value)[:limit]))


def case_line(case_ids):
    return " · ".join(f"{get_case(key)['emoji']} {safe(get_case(key)['name'], 40)} ×{count}" for key, count in Counter(case_ids).items())


def participant(user_id, is_bot=False, bot_name=None):
    if is_bot or user_id < 0:
        return f"🤖 {safe(bot_name or 'Bot', 35)}"
    return f"<@{user_id}>"


def battle_embed(battle, page=0):
    result = battle["result"]
    if page and result:
        round_result = result["rounds"][min(page, len(result["rounds"])) - 1]
        case = get_case(round_result["case_id"])
        embed = card("Bitwy", title=f"🎲 Bitwa #{battle['id']} · Runda {round_result['number']}/{len(battle['case_ids'])}",
                              description=f"{case['emoji']} **{case['name']}** · {MODES[battle['mode']]}", colour=ACCENT)
        for entry in round_result["drops"]:
            item = entry["item"]
            name = ("StatTrak™ " if item["stattrak"] else "") + item["name"]
            embed.add_field(name=f"Drużyna {entry['team']} · miejsce {entry['seat'] + 1}",
                            value=f"{participant(entry['roller_id'], entry.get('is_bot', False), entry.get('bot_name'))}\n**{safe(name)}** · {safe(item['wear'])}\n{money(item['value'])}", inline=True)
        if battle["mode"] in RUSH_MODES:
            embed.add_field(name="🏁 Punkty po tej rundzie", value="\n".join(
                f"Drużyna {entry['team']} · **{entry['points']} pkt** · {money(entry['value'])}"
                + (" · **+1 pkt**" if entry["point"] else "") for entry in round_result["scores"]), inline=False)
        if round_result.get("jackpot"):
            embed.add_field(name="🎟️ Szanse po tej rundzie", value="\n".join(
                f"Drużyna {entry['team']} · **{entry['percent']}** · {money(entry['value'])}"
                for entry in round_result["jackpot"]["entries"]), inline=False)
        embed.set_footer(text=f"Strona {page + 1}/{len(result['rounds']) + 1} · Wyniki są zapisane w bazie · battle:{battle['id']}")
        return embed
    colour = SUCCESS if battle["status"] == "finished" else (ACCENT if battle["status"] == "waiting" else MUTED)
    embed = card("Bitwy", title=f"⚔️ Bitwa #{battle['id']} · {battle['format']}",
                          description=f"**{STATES[battle['status']]}**\n{MODES[battle['mode']]} · {MODE_RULES[battle['mode']]}", colour=colour)
    embed.add_field(name="📦 Rundy", value=case_line(battle["case_ids"]), inline=False)
    embed.add_field(name="🪙 Wpisowe na osobę", value=money(battle["cost"]))
    embed.add_field(name="👥 Gracze", value=f"{len(battle['players'])}/{battle['capacity']}")
    if battle.get("bot_count", 0):
        embed.add_field(name="🤖 Wirtualni gracze", value=f"{battle['bot_count']} botów · bez wpisowego")
    if battle["status"] == "waiting":
        vacant = battle["capacity"] - len(battle["players"])
        embed.add_field(name="🚦 Gotowość lobby", value=(
            f"Wolne miejsca: **{vacant}**. Dołącz do wybranej drużyny albo uzupełnij skład botami jako organizator."
            if vacant else "✅ Komplet. Organizator może rozpocząć bitwę."
        ), inline=False)
        embed.add_field(name="⏳ Koniec zapisów", value=f"<t:{battle['expires_at']}:R>")
    for team in range(1, battle["team_count"] + 1):
        players = [player for player in battle["players"] if player["team"] == team]
        text = "\n".join(f"{'👑 ' if player['user_id'] == battle['owner_id'] else ''}"
                         + participant(player['user_id'], player.get('is_bot', False), player.get('bot_name')) for player in players)
        empty = battle["team_size"] - len(players)
        text += ("\n" if text and empty else "") + "\n".join("▫️ Wolne miejsce" for _ in range(empty))
        if result:
            team_result = result["teams"][team - 1]
            if battle["mode"] in RUSH_MODES:
                text += f"\n🏁 Wygrane rundy · **{team_result['points']} pkt**"
            text += f"\nSuma · **{money(team_result['total'])}**"
            if result.get("jackpot"):
                chance = next(entry for entry in result["jackpot"]["entries"] if entry["team"] == team)
                text += f"\n🎟️ Szansa · **{chance['percent']}**"
            if battle["mode"] in {"terminal", "under_terminal"}:
                text += f"\nOstatnia runda · **{money(team_result['final'])}**"
            if team_result["winner"]:
                text += "\n🏆 **Zwycięzcy**"
        embed.add_field(name=f"Drużyna {team}", value=text or "Brak graczy", inline=True)
    if result:
        if result.get("jackpot"):
            lottery = result["jackpot"]
            # Seeds and exact ticket ranges are stored in SQLite; show enough
            # to verify the draw without overflowing Discord field limits.
            embed.add_field(name="🎰 Finałowe losowanie Jackpot", value=(
                f"Wygrywa **drużyna {lottery['winning_team']}**.\n"
                f"Wylosowany bilet · **{lottery['ticket']}** z zakresu 0–{lottery['total_weight'] - 1}.\n"
                "Szanse wynikały z dropów wszystkich rund; wyższa szansa nie gwarantuje zwycięstwa."
            ), inline=False)
        awards = "\n".join(f"{participant(allocation['user_id'], allocation.get('is_bot', False), allocation.get('bot_name'))} · "
                           f"**{allocation['count']} skinów** · {money(allocation['value'])}"
                           + (" · przepadają" if allocation.get("is_bot", False) else " · w ekwipunku")
                           for allocation in result["allocations"])
        embed.add_field(name=f"🎁 Pula {money(result['pool_value'])}", value=awards, inline=False)
        if result.get("bonus_value", 0):
            embed.add_field(name="⚖️ Wyrównanie nagród", value=(
                f"Każde miejsce zwycięskiej drużyny otrzymuje wartość **{money(result['equal_target_value'])}**.\n"
                f"Dodano **{len(result['equalization'])} skinów wyrównujących** o łącznej wartości **{money(result['bonus_value'])}**.\n"
                f"Pula po wyrównaniu · **{money(result['total_awarded_value'])}**"
            ), inline=False)
        if result.get("discarded_count", 0):
            embed.add_field(name="🤖 Udziały botów", value=f"{result['discarded_count']} skinów · {money(result['discarded_value'])}\n"
                            "Te nagrody przepadają. Do ekwipunków trafiają tylko udziały graczy.", inline=False)
        if len(result["tied_teams"]) > 1:
            embed.add_field(name="🤝 Remis", value="Wygrana drużyna została wybrana przez losowanie z zapisanego ziarna.", inline=False)
        embed.add_field(name="🔓 Ujawnione ziarno", value=f"`{battle['seed_reveal']}`", inline=False)
    elif battle["status"] in {"cancelled", "expired"}:
        embed.add_field(name="↩️ Monety zwrócone", value="Każdy zapisany gracz odzyskał pełne wpisowe.", inline=False)
    else:
        embed.add_field(name="📌 Zasady", value="Wpisowe pobierane przy zapisie. Start po zapełnieniu lobby, na decyzję organizatora. "
                        "Pula jest dzielona w zwycięskiej drużynie. Różnice wartości wyrównujemy dodatkowymi skinami. "
                        "Udziały botów przepadają. W Jackpot finał jest losowany według szans; w pozostałych trybach losujemy przy remisie. "
                        "Przy opuszczeniu lub anulowaniu lobby otrzymasz pełny zwrot.", inline=False)
    embed.add_field(name="🔐 SHA-256 ziarna", value=f"`{battle['seed_commit']}`", inline=False)
    embed.set_footer(text=f"Wirtualna waluta i skiny serwera · battle:{battle['id']}")
    return embed


def battle_animation_frames(battle):
    return battle_frames(battle, reveal_round=battle_embed, participant=participant, money=money)


class BattleBrowserSelect(discord.ui.Select):
    def __init__(self, battles):
        super().__init__(placeholder="Wybierz bitwę, aby otworzyć lobby lub wynik", options=[
            discord.SelectOption(label=f"#{battle['id']} · {battle['format']} · {MODES[battle['mode']]}"[:100],
                                 value=str(battle["id"]), emoji="⚔️" if battle["status"] == "waiting" else "📜",
                                 description=f"{STATES[battle['status']]} · {len(battle['case_ids'])} rund · {money(battle['cost'])}"[:100])
            for battle in battles[:10]
        ])

    async def callback(self, interaction):
        view = self.view
        battle_id = int(self.values[0])
        if battle_id not in view.battle_ids:
            raise UserError("Wybierz bitwę z aktualnej listy.")
        await defer(interaction)
        await view.cog.show(interaction, battle_id)


class BattleBrowserView(SafeView):
    def __init__(self, cog, guild_id, user_id, battles):
        super().__init__(timeout=180)
        self.cog, self.guild_id, self.user_id = cog, guild_id, user_id
        self.battle_ids = frozenset(battle["id"] for battle in battles[:10])
        if battles:
            self.add_item(BattleBrowserSelect(battles))

    async def interaction_check(self, interaction):
        if not await super().interaction_check(interaction):
            return False
        require_module(interaction, "cases")
        self.cog.ensure_open()
        if interaction.guild_id != self.guild_id or interaction.user.id != self.user_id:
            raise UserError("Otwórz własną listę bitew przez `/skrzynki bitwy lista` lub `historia`.")
        return True


class BattleResultView(SafeView):
    def __init__(self, cog, guild_id, battle_id, user_id, page=0):
        super().__init__(timeout=180)
        self.cog, self.guild_id, self.battle_id, self.user_id, self.page = cog, guild_id, battle_id, user_id, page
        battle = cog.store.get(guild_id, battle_id)
        self.previous.disabled = page <= 0
        self.next_page.disabled = battle["result"] is None or page >= len(battle["case_ids"])

    async def interaction_check(self, interaction):
        if not await super().interaction_check(interaction):
            return False
        require_module(interaction, "cases")
        self.cog.ensure_open()
        if interaction.guild_id != self.guild_id or interaction.user.id != self.user_id:
            raise UserError("Otwórz własny podgląd wyników przyciskiem na panelu bitwy.")
        if self.cog.animating(self.battle_id):
            raise UserError("Trwa odkrywanie rund na publicznym panelu. Za chwilę pokażemy pełny wynik.")
        return True

    async def go(self, interaction, page):
        battle = self.cog.store.get(self.guild_id, self.battle_id)
        page = max(0, min(page, len(battle["case_ids"]) if battle["result"] else 0))
        view = BattleResultView(self.cog, self.guild_id, self.battle_id, self.user_id, page)
        await interaction.response.edit_message(embed=battle_embed(battle, page), view=view, allowed_mentions=NO_MENTIONS)
        self.stop()

    @discord.ui.button(label="Poprzednia", emoji="◀️", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction, button):
        await self.go(interaction, self.page - 1)

    @discord.ui.button(label="Następna", emoji="▶️", style=discord.ButtonStyle.secondary)
    async def next_page(self, interaction, button):
        await self.go(interaction, self.page + 1)


class BattlePanel(SafeView):
    def __init__(self, cog, teams=4, finished=False, *, battle=None):
        super().__init__(timeout=None)
        self.cog = cog
        self.choose_team.options = [discord.SelectOption(label=f"Drużyna {team}", value=str(team), emoji="👥") for team in range(1, teams + 1)]
        self.bot_team.options = [discord.SelectOption(label=f"Dodaj bota · Drużyna {team}", value=str(team), emoji="🤖") for team in range(1, teams + 1)]
        if battle is not None and not finished:
            occupancy = Counter(player["team"] for player in battle["players"])
            for select in (self.choose_team, self.bot_team):
                for option in select.options:
                    available = battle["team_size"] - occupancy[int(option.value)]
                    option.description = f"Wolne miejsca: {available}" if available else "Komplet"
                select.disabled = len(battle["players"]) == battle["capacity"]
            self.start.disabled = len(battle["players"]) < battle["capacity"]
            self.fill_bots.disabled = self.choose_team.disabled
            self.remove_bots.disabled = not battle.get("bot_count")
        if finished:
            for item in tuple(self.children):
                if item is not self.result:
                    self.remove_item(item)

    async def interaction_check(self, interaction):
        if not await super().interaction_check(interaction):
            return False
        require_module(interaction, "cases")
        self.cog.ensure_open()
        return True

    def battle(self, interaction):
        if interaction.message is None:
            raise UserError("Otwórz panel bitwy na kanale.")
        return self.cog.store.from_message(interaction.guild_id, interaction.message.id)

    @discord.ui.select(placeholder="Dołącz do drużyny · pobiera wpisowe", custom_id="cases:battle:join", row=0,
                       options=[discord.SelectOption(label="Drużyna 1", value="1")])
    async def choose_team(self, interaction, select):
        battle = self.battle(interaction)
        await self.cog.perform(interaction, "join", battle["id"], team=int(select.values[0]))

    @discord.ui.button(label="Opuść", emoji="↩️", style=discord.ButtonStyle.secondary, custom_id="cases:battle:leave", row=1)
    async def leave(self, interaction, button):
        await self.cog.perform(interaction, "leave", self.battle(interaction)["id"])

    @discord.ui.button(label="Start", emoji="⚔️", style=discord.ButtonStyle.success, custom_id="cases:battle:start", row=1)
    async def start(self, interaction, button):
        await self.cog.perform(interaction, "start", self.battle(interaction)["id"])

    @discord.ui.button(label="Anuluj", emoji="✖️", style=discord.ButtonStyle.danger, custom_id="cases:battle:cancel", row=1)
    async def cancel(self, interaction, button):
        await self.cog.perform(interaction, "cancel", self.battle(interaction)["id"])

    @discord.ui.button(label="Wynik i rundy", emoji="📊", style=discord.ButtonStyle.primary, custom_id="cases:battle:result", row=1)
    async def result(self, interaction, button):
        await self.cog.show(interaction, self.battle(interaction)["id"])

    @discord.ui.select(placeholder="Organizator: dodaj bota do drużyny", custom_id="cases:battle:bot-team", row=2,
                       options=[discord.SelectOption(label="Drużyna 1", value="1")])
    async def bot_team(self, interaction, select):
        await self.cog.perform(interaction, "add_bots", self.battle(interaction)["id"], team=int(select.values[0]), count=1)

    @discord.ui.button(label="Uzupełnij botami", emoji="🤖", style=discord.ButtonStyle.primary, custom_id="cases:battle:fill-bots", row=3)
    async def fill_bots(self, interaction, button):
        await self.cog.perform(interaction, "add_bots", self.battle(interaction)["id"])

    @discord.ui.button(label="Usuń boty", emoji="➖", style=discord.ButtonStyle.secondary, custom_id="cases:battle:remove-bots", row=3)
    async def remove_bots(self, interaction, button):
        await self.cog.perform(interaction, "remove_bots", self.battle(interaction)["id"])


class Battles(commands.Cog):
    battle_group = app_commands.Group(name="bitwy", description="Bitwy na skrzynki i wyniki drużyn", guild_only=True)

    def __init__(self, bot):
        self.bot = bot
        self.store = BattleStore(bot.game_store)
        self.persistent = BattlePanel(self)
        self.publish_locks = WeakValueDictionary()
        self.recovery_cursor = 0
        self.animations = {}
        self.closing = False

    async def cog_load(self):
        self.bot.add_view(self.persistent)
        self.recover.start()

    async def cog_unload(self):
        self.closing = True
        self.recover.cancel()
        running = tuple(self.animations.values())
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)
        self.animations.clear()
        self.persistent.stop()

    def ensure_open(self):
        if self.closing:
            raise UserError("Moduł bitew jest właśnie zamykany. Spróbuj ponownie po uruchomieniu bota.")

    def view(self, battle):
        if battle["status"] not in {"waiting", "finished"}:
            return None
        return BattlePanel(self, battle["team_count"], finished=battle["status"] == "finished", battle=battle)

    def animating(self, battle_id):
        task = self.animations.get(battle_id)
        return task is not None and not task.done()

    async def panel_target(self, battle):
        channel = self.bot.get_channel(battle["channel_id"]) if battle["channel_id"] else None
        if channel is None and battle["channel_id"]:
            channel = await self.bot.fetch_channel(battle["channel_id"])
        if channel is None or getattr(getattr(channel, "guild", None), "id", None) != battle["guild_id"] or not hasattr(channel, "send"):
            return None, None
        message = None
        if battle["message_id"]:
            try:
                message = await channel.fetch_message(battle["message_id"])
            except discord.NotFound:
                pass
        if message is None:
            # Reuse a sent panel after a crash between Discord send and DB save.
            async for previous in channel.history(limit=30):
                if previous.author.id != self.bot.user.id:
                    continue
                if any((embed.footer.text or "").endswith(f"battle:{battle['id']}") for embed in previous.embeds):
                    message = previous
                    break
        return channel, message

    async def publish(self, battle, *, timeout=8):
        try:
            async with asyncio.timeout(timeout):
                return await self.publish_panel(battle)
        except TimeoutError as error:
            log_error(LOG, "Przekroczono czas publikacji panelu bitwy", error)
            return False

    async def publish_panel(self, battle):
        active = self.animations.get(battle["id"])
        if active is not None and not active.done() and active is not asyncio.current_task():
            return False
        lock = self.publish_locks.setdefault(battle["id"], asyncio.Lock())
        async with lock:
            active = self.animations.get(battle["id"])
            if active is not None and not active.done() and active is not asyncio.current_task():
                return False
            battle = self.store.get(battle["guild_id"], battle["id"])
            try:
                channel, message = await self.panel_target(battle)
                if channel is None:
                    return False
                view = self.view(battle)
                if message is None:
                    message = await channel.send(embed=battle_embed(battle), view=view, allowed_mentions=NO_MENTIONS)
                else:
                    await message.edit(embed=battle_embed(battle), view=view, allowed_mentions=NO_MENTIONS)
                self.store.bind_message(battle["guild_id"], battle["id"], channel.id, message.id, revision=battle["revision"])
                return True
            except (discord.HTTPException, OSError, TimeoutError, aiohttp.ClientError) as error:
                log_error(LOG, "Nie udało się opublikować panelu bitwy", error)
                return False

    async def animate_battle(self, battle):
        """Reveal a committed battle under the same lock used by recovery edits."""
        battle_id = battle["id"]
        lock = self.publish_locks.setdefault(battle_id, asyncio.Lock())
        try:
            async with lock:
                try:
                    async with asyncio.timeout(8):
                        channel, message = await self.panel_target(battle)
                    if channel is None:
                        return
                    frames = battle_animation_frames(battle)
                    first_frame_shown = message is None
                    if first_frame_shown:
                        async with asyncio.timeout(8):
                            message = await channel.send(embed=frames[0], view=None, allowed_mentions=NO_MENTIONS)
                        # This is not the final publication. A crash must retain
                        # dirty=1 so startup recovery replaces the animation.
                        self.store.bind_message(battle["guild_id"], battle_id, channel.id, message.id, revision=-1)
                    await animate_frames(message.edit, frames, first_frame_shown=first_frame_shown)
                except (discord.HTTPException, OSError, TimeoutError, aiohttp.ClientError) as error:
                    log_error(LOG, "Przerwano prezentację rund bitwy", error)
        finally:
            try:
                await self.publish(battle, timeout=2 if self.closing else 8)
            finally:
                if self.animations.get(battle_id) is asyncio.current_task():
                    self.animations.pop(battle_id, None)

    @tasks.loop(seconds=60)
    async def recover(self):
        try:
            self.store.expire()
            batch = self.store.panels_to_refresh(after_id=self.recovery_cursor)
            if not batch and self.recovery_cursor:
                batch = self.store.panels_to_refresh()
            self.recovery_cursor = batch[-1]["id"] if batch else 0
            await asyncio.gather(*(self.publish(battle) for battle in batch))
        except Exception as error:
            log_error(LOG, "Błąd odtwarzania lub zamykania lobby bitew", error)

    @recover.before_loop
    async def before_recover(self):
        await self.bot.wait_until_ready()

    async def cancel_guild(self, guild_id, actor_id, request_id):
        """Disabling cases releases every lobby's reservation immediately."""
        cancelled = [self.store.cancel(guild_id, actor_id, battle["id"],
                                      f"disable:{request_id}:{battle['id']}", administrator=True)
                     for battle in self.store.list_open(guild_id)]
        results = await asyncio.gather(*(self.publish(battle) for battle in cancelled), return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                log_error(LOG, "Nie udało się odświeżyć anulowanej bitwy", result)
        return cancelled

    async def show(self, interaction, battle_id):
        self.ensure_open()
        require_module(interaction, "cases")
        battle = self.store.get(interaction.guild_id, battle_id)
        if self.animating(battle_id):
            return await reply(interaction, "🎰 Trwa odkrywanie rund na publicznym panelu. Pełny wynik pojawi się po animacji.")
        if battle["status"] == "waiting":
            await defer(interaction)
            restored = await self.publish(battle)
            battle = self.store.get(interaction.guild_id, battle_id)
            if self.animating(battle_id):
                return await reply(interaction, "🎰 Trwa odkrywanie rund na publicznym panelu. Pełny wynik pojawi się po animacji.")
            if battle["status"] == "waiting":
                embed = battle_embed(battle)
                view = SafeView(timeout=180)
                if restored and battle["channel_id"] and battle["message_id"]:
                    view.add_item(discord.ui.Button(label="Otwórz publiczne lobby", emoji="⚔️", style=discord.ButtonStyle.link,
                        url=f"https://discord.com/channels/{battle['guild_id']}/{battle['channel_id']}/{battle['message_id']}"))
                    embed.add_field(name="📌 Sterowanie bitwą", value="Dołączanie, boty, start i anulowanie są na publicznym panelu. Otwórz go przyciskiem poniżej.", inline=False)
                else:
                    embed.add_field(name="⏳ Panel chwilowo niedostępny", value="Nie udało się odtworzyć publicznego lobby. Spróbuj ponownie za chwilę; wpisowe i stan bitwy pozostają zapisane.", inline=False)
                return await reply(interaction, embed=embed, view=view if view.children else None)
        await reply(interaction, embed=battle_embed(battle), view=BattleResultView(self, interaction.guild_id, battle_id, interaction.user.id))

    async def perform(self, interaction, action, battle_id, team=None, count=None):
        self.ensure_open()
        require_module(interaction, "cases")
        await defer(interaction)
        self.ensure_open()
        if action == "start":
            previous = self.store.get(interaction.guild_id, battle_id)
            if self.animating(battle_id):
                return await reply(interaction, "🎰 Ta bitwa już odkrywa rundy. Obserwuj jej publiczny panel.")
            battle = self.store.start(interaction.guild_id, interaction.user.id, battle_id, str(interaction.id), administrator=admin(interaction))
            if previous["status"] != "finished":
                animation = asyncio.create_task(self.animate_battle(battle), name=f"battle-reveal-{battle_id}")
                self.animations[battle_id] = animation
                await reply(interaction, "🎰 Start! Odkrywamy kolejne rundy na publicznym panelu bitwy.")
                await asyncio.shield(animation)
            await reply(interaction, "🏆 Bitwa rozstrzygnięta. Sprawdź przyznane skiny i udziały botów.", embed=battle_embed(battle),
                        view=BattleResultView(self, interaction.guild_id, battle_id, interaction.user.id))
            return
        kwargs = {"administrator": admin(interaction)} if action in {"cancel", "add_bots", "remove_bots"} else {}
        if action == "join":
            battle = self.store.join(interaction.guild_id, interaction.user.id, battle_id, team, str(interaction.id))
        else:
            if action in {"add_bots", "remove_bots"}:
                kwargs["team"] = team
            if action == "add_bots":
                kwargs["count"] = count
            battle = getattr(self.store, action)(interaction.guild_id, interaction.user.id, battle_id, str(interaction.id), **kwargs)
        messages = {"join": "✅ Zapisano do bitwy. Wpisowe czeka w puli.", "leave": "↩️ Opuszczono bitwę i zwrócono wpisowe.",
                    "cancel": "⚪ Anulowano bitwę. Wpisowe zostało zwrócone.",
                    "add_bots": "🤖 Dodano boty. Organizator może rozpocząć pełną bitwę przyciskiem Start.",
                    "remove_bots": "👥 Usunięto wybrane boty. Miejsca są ponownie dostępne dla graczy."}
        await reply(interaction, messages[action])
        await self.publish(battle)

    @battle_group.command(name="stworz", description="Utwórz lobby i zarezerwuj swoje wpisowe")
    @app_commands.describe(skrzynki="ID, np. starter*3,neon*2. Maksymalnie 10 rund.", format="Liczba drużyn i graczy", tryb="Sposób wyboru zwycięzcy",
                           boty="Wypełnij wszystkie wolne miejsca botami, żeby zagrać od razu")
    @app_commands.choices(format=[app_commands.Choice(name=key, value=key) for key in FORMATS],
                          tryb=[app_commands.Choice(name=value, value=key) for key, value in MODES.items()])
    async def create(self, interaction: discord.Interaction, skrzynki: app_commands.Range[str, 1, 300],
                     format: app_commands.Choice[str], tryb: app_commands.Choice[str], boty: bool = False):
        self.ensure_open()
        require_module(interaction, "cases")
        if interaction.channel is None or not hasattr(interaction.channel, "send"):
            raise UserError("Utwórz bitwę na kanale tekstowym serwera.")
        await defer(interaction)
        self.ensure_open()
        battle = self.store.create(interaction.guild_id, interaction.user.id, parse_cases(skrzynki), format.value, tryb.value,
                                   str(interaction.id), channel_id=interaction.channel_id, bots=boty)
        if not await self.publish(battle):
            self.store.cancel(interaction.guild_id, interaction.user.id, battle["id"], f"publish-failed:{battle['id']}", administrator=True)
            raise UserError("Nie udało się opublikować lobby. Bitwa została anulowana, a wpisowe zwrócone. Sprawdź uprawnienia kanału.")
        battle = self.store.get(interaction.guild_id, battle["id"])
        link = f"https://discord.com/channels/{interaction.guild_id}/{battle['channel_id']}/{battle['message_id']}"
        await reply(interaction, f"⚔️ Utworzono [bitwę #{battle['id']}]({link}). Wpisowe **{money(battle['cost'])}** zostało zarezerwowane.")

    async def add_bots(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1],
                       druzyna: app_commands.Range[int, 1, 4] | None = None, ilosc: app_commands.Range[int, 1, 5] | None = None):
        await self.perform(interaction, "add_bots", numer, team=druzyna, count=ilosc)

    async def remove_bots(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1],
                          druzyna: app_commands.Range[int, 1, 4] | None = None):
        await self.perform(interaction, "remove_bots", numer, team=druzyna)

    @create.autocomplete("skrzynki")
    async def case_autocomplete(self, interaction, current):
        return [app_commands.Choice(name=f"{case['emoji']} {case['name']} · {money(case['price'])}", value=key)
                for key, case in CASES.items() if current.lower() in key or current.lower() in case["name"].lower()][:25]

    async def join(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1], druzyna: app_commands.Range[int, 1, 4]):
        await self.perform(interaction, "join", numer, druzyna)

    async def leave(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1]):
        await self.perform(interaction, "leave", numer)

    async def start(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1]):
        await self.perform(interaction, "start", numer)

    async def cancel(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1]):
        await self.perform(interaction, "cancel", numer)

    async def show_command(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1]):
        await self.show(interaction, numer)

    @battle_group.command(name="lista", description="Pokaż otwarte lobby na tym serwerze")
    async def list_command(self, interaction: discord.Interaction):
        require_module(interaction, "cases")
        battles = self.store.list_open(interaction.guild_id)
        lines = [f"**#{battle['id']} · {battle['format']} · {MODES[battle['mode']]}**\n"
                 f"{len(battle['players'])}/{battle['capacity']} graczy · {len(battle['case_ids'])} rund · {money(battle['cost'])} · <t:{battle['expires_at']}:R>"
                 for battle in battles]
        embed = card("Bitwy", title="⚔️ Otwarte bitwy", description="\n\n".join(lines) or "Nie ma jeszcze lobby. Utwórz je przez `/skrzynki bitwy stworz`.", colour=ACCENT)
        view = BattleBrowserView(self, interaction.guild_id, interaction.user.id, battles) if battles else None
        await reply(interaction, embed=embed, view=view)

    @battle_group.command(name="historia", description="Pokaż Twoje ostatnie rozstrzygnięte lub anulowane bitwy")
    async def history(self, interaction: discord.Interaction):
        require_module(interaction, "cases")
        battles = self.store.history(interaction.guild_id, interaction.user.id)
        lines = [f"**#{battle['id']} · {battle['format']} · {MODES[battle['mode']]}**\n{STATES[battle['status']]}"
                 + (" · 🎰 Trwa odkrywanie rund" if self.animating(battle["id"]) else
                    f" · Drużyna {battle['result']['winning_team']} · Pula {money(battle['result']['pool_value'])}" if battle["result"] else " · Wpisowe zwrócone")
                 for battle in battles]
        view = BattleBrowserView(self, interaction.guild_id, interaction.user.id, battles) if battles else None
        await reply(interaction, embed=card("Bitwy", title="📜 Twoje bitwy", description="\n\n".join(lines) or "Tutaj pojawią się Twoje zakończone bitwy.", colour=ACCENT), view=view)


async def setup(bot):
    await bot.add_cog(Battles(bot))
