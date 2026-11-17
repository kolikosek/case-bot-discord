"""Private Discord panels for the economy's solo heists."""
import asyncio
import logging
import math
import time

import discord
from discord.ext import commands

from utils.common import UserError, defer, log_error, reply, require_module
from utils.style import ACCENT, DANGER, SUCCESS, WARNING
from .game_animation import AnimationFrame, NETWORK_ERRORS, animate_frames, progress_bar
from .game_ui import OwnedView, action_embed, coins
from .heist_catalog import PUZZLE_NAMES
from .heist_store import HeistStore, LOCATIONS


LOG = logging.getLogger("discordbot.heists")
STAGE_STYLE = {
    "symbol": ("🔎", 0x16A085),
    "odd": ("🔦", 0x3498DB),
    "sequence": ("💡", 0x9B59B6),
    "number": ("🔢", 0x4263EB),
    "wires": ("⚡", 0xE67E22),
    "order": ("🗂️", 0x17806D),
    "cipher": ("📟", 0xC06BDC),
    "grid": ("🗺️", 0x2471A3),
}
OUTCOMES = {
    "success": ("✅ Napad udany", "Zadanie wykonane. Nagroda trafiła do portfela.", SUCCESS),
    "failed": ("🚨 Nieudana próba", "Zła odpowiedź zakończyła próbę.", DANGER),
    "abandoned": ("🏳️ Próba przerwana", "Akcja została porzucona.", WARNING),
    "expired": ("⏰ Czas minął", "Czas na odpowiedź dobiegł końca.", WARNING),
}


def availability(overview, selected, now):
    ready = overview["cooldowns"].get(selected, 0)
    if ready > now:
        return False, f"🕒 Następna próba <t:{math.ceil(ready)}:R>"
    missing = LOCATIONS[selected]["cost"] - overview["balance"]
    if missing > 0:
        return False, f"🔒 Brakuje **{coins(missing)}**"
    return True, "🟢 Gotowy do rozpoczęcia"


def cooldown_text(seconds):
    hours, minutes = divmod(seconds // 60, 60)
    return " ".join(part for part in (f"{hours} godz." if hours else "", f"{minutes} min" if minutes else "") if part)


def menu_embed(overview, result=None, *, selected=None):
    selected = selected or (result["location"] if result else next(iter(LOCATIONS)))
    location = LOCATIONS[selected]
    embed = action_embed("Napady", "🕵️ Napady · tablica akcji", "Wybierz miejsce z listy. Koszt wejścia pobierze przycisk startu.", colour=ACCENT)
    if result is not None:
        title, description, colour = OUTCOMES[result["status"]]
        passed = result["total_stages"] if result["status"] == "success" else result["stage"]
        net = result["reward"] - result["cost"]
        embed = action_embed("Napady", title, f"**{LOCATIONS[result['location']]['name']}** · {description}\n"
                             f"Zaliczone etapy **{passed}/{result['total_stages']}**\n"
                             f"Koszt **{coins(result['cost'])}** · wypłata **{coins(result['reward'])}**\n"
                             f"Wynik netto **{'+' if net >= 0 else '−'}{coins(abs(net))}**", colour=colour)
    embed.add_field(name=f"{location['emoji']} {location['name']}", value=location["description"], inline=False)
    embed.add_field(name="🎟️ Koszt wejścia", value=coins(location["cost"]))
    embed.add_field(name="💰 Wypłata za sukces", value=coins(location["payout"]))
    embed.add_field(name="⏱️ Wspólny limit", value=f"**{location['seconds']} s** na wszystkie etapy")
    route = "\n".join(f"`{number:02d}` {PUZZLE_NAMES[kind]}" for number, kind in enumerate(location["games"], 1))
    embed.add_field(name=f"🎯 Plan akcji · {len(location['games'])}", value=route, inline=False)
    _, status = availability(overview, selected, time.time())
    embed.add_field(name="Dostępność", value=f"{status}\nOdnowienie **{cooldown_text(location['cooldown'])}**", inline=False)
    embed.set_footer(text=f"Portfel · {coins(overview['balance'])} • jedna aktywna próba na serwerze")
    return embed


def stage_progress(result):
    passed, total = result["stage"], result["total_stages"]
    return f"**Etap {passed + 1}/{total}** · {progress_bar(passed, total, width=total)}"


def round_embed(result):
    location = LOCATIONS[result["location"]]
    icon, colour = STAGE_STYLE[result["kind"]]
    remaining = max(0, math.ceil(result["expires_at"] - time.time()))
    embed = action_embed("Napady", f"{icon} {result['puzzle_name']}",
                         f"**{location['name']}** · {stage_progress(result)}\n\n{result['prompt']}",
                         colour=WARNING if remaining <= 10 else colour)
    embed.add_field(name="⏳ Czas przy wyświetleniu", value=f"**{remaining} s**\nKoniec <t:{math.ceil(result['expires_at'])}:R>")
    embed.add_field(name="🧩 Ruch w minigrze", value=f"{result['stage_step'] + 1}/{result['stage_steps']}")
    embed.add_field(name="🏅 Wypłata za sukces", value=coins(result["payout"]))
    embed.set_footer(text="Porzucenie próby lub upływ czasu oznacza utratę kosztu wejścia.")
    return embed


def heist_frames(result, *, reveal=False, remaining=None):
    if result["status"] == "active":
        preview = result["preview"]
        # Puzzles without a memory step can be played as soon as they are shown.
        if not reveal or result["stage_step"] > 0 or not preview:
            return []
        _, colour = STAGE_STYLE[result["kind"]]
        sequence = "\n".join(f"**{index}.** {symbol}" for index, symbol in enumerate(preview, 1))
        instruction = "Zapamiętaj kolejność znaków." if len(preview) > 1 else "Zapamiętaj ten znak."
        duration = 0.8 if remaining is not None and remaining < 4 else 1.9
        frame = AnimationFrame(section="Napady", title="👁️ Podgląd znaków",
                               description=f"{stage_progress(result)}\n{instruction}\n\n{sequence}",
                               colour=colour, duration=duration)
        frame.set_footer(text="Za chwilę znaki znikną i pojawią się przyciski odpowiedzi.")
        return [frame]
    status = result["status"]
    if status == "success":
        total = result["total_stages"]
        return [AnimationFrame(section="Napady", title="🔓 Wszystkie etapy zaliczone",
                               description=f"{progress_bar(total, total, width=total)}\nŁup **{coins(result['reward'])}**",
                               colour=SUCCESS, duration=1.1)]
    if status == "failed":
        return [AnimationFrame(section="Napady", title="🚨 Włącza się alarm",
                               description=f"{stage_progress(result)}\nBłędna odpowiedź kończy próbę.",
                               colour=DANGER)]
    return []


class HeistLocationSelect(discord.ui.Select):
    def __init__(self, selected):
        super().__init__(placeholder="Wybierz miejsce", row=0, options=[
            discord.SelectOption(label=location["name"], emoji=location["emoji"], value=key,
                                 description=f"{coins(location['cost'])} · etapy {len(location['games'])} · {location['seconds']} s",
                                 default=key == selected)
            for key, location in LOCATIONS.items()
        ])

    async def callback(self, interaction):
        selected = self.values[0]
        if selected not in LOCATIONS:
            raise UserError("Wybierz miejsce z aktualnej listy napadów.")
        await self.view.cog.show(interaction, edit=True, selected=selected)


class HeistMenu(OwnedView):
    def __init__(self, cog, guild_id, owner_id, overview, selected=None):
        super().__init__(owner_id, guild_id=guild_id, module="economy")
        self.cog = cog
        self.selected = selected or next(iter(LOCATIONS))
        self.start.disabled = not availability(overview, self.selected, time.time())[0]
        self.start.label = f"Rozpocznij · {coins(LOCATIONS[self.selected]['cost'])}"
        self.add_item(HeistLocationSelect(self.selected))

    @discord.ui.button(label="Rozpocznij", emoji="▶️", style=discord.ButtonStyle.primary, row=1)
    async def start(self, interaction, button):
        await self.cog.act(interaction, location=self.selected)

    @discord.ui.button(label="Odśwież napady", emoji="🔄", style=discord.ButtonStyle.secondary, row=1)
    async def refresh(self, interaction, button):
        await self.cog.show(interaction, edit=True, selected=self.selected)

    @discord.ui.button(label="Ostatnie napady", emoji="🧾", style=discord.ButtonStyle.secondary, row=1)
    async def history(self, interaction, button):
        self.cog.require_open(interaction)
        rows = self.cog.store.history(self.guild_id, self.owner_id)
        lines = []
        for attempt in rows:
            place = LOCATIONS[attempt["location"]]
            outcome = OUTCOMES[attempt["status"]][0]
            net = (attempt["payout"] if attempt["status"] == "success" else 0) - attempt["cost"]
            lines.append(f"**#{attempt['id']} · {place['emoji']} {place['name']}**\n"
                         f"{outcome} · **{'+' if net >= 0 else '−'}{coins(abs(net))}**")
        await reply(interaction, embed=action_embed("Napady", "🧾 Ostatnie napady", "\n\n".join(lines) or "Ukończ lub rozpocznij pierwszą próbę.", colour=ACCENT))


class HeistRound(OwnedView):
    def __init__(self, cog, guild_id, owner_id, result):
        super().__init__(owner_id, guild_id=guild_id, module="economy", timeout=120)
        self.cog = cog
        self.heist_id, self.step = result["id"], result["step"]
        if not result["preview"] or result["stage_step"] != 0:
            self.remove_item(self.preview)
        if result["kind"] == "grid":
            per_row = 3
        else:
            per_row = 2 if any(len(label) > 12 for label in result["options"]) else 5
        for index, label in enumerate(result["options"]):
            row = index // per_row
            button = discord.ui.Button(label=str(label), style=discord.ButtonStyle.primary, row=row)

            async def choose(interaction, index=index):
                await self.cog.act(interaction, heist_id=self.heist_id, step=self.step, choice=index,
                                   previous_stage=result["stage"])

            button.callback = choose
            self.add_item(button)

    @discord.ui.button(label="Porzuć próbę", emoji="🏳️", style=discord.ButtonStyle.danger, row=3)
    async def abandon(self, interaction, button):
        await self.cog.act(interaction, heist_id=self.heist_id, step=self.step)

    @discord.ui.button(label="Powtórz podgląd", emoji="👁️", style=discord.ButtonStyle.secondary, row=3)
    async def preview(self, interaction, button):
        await self.cog.show(interaction, edit=True)


class Heists(commands.Cog):
    def __init__(self, bot):
        self.store = HeistStore(bot.game_store)
        self.busy = set()
        self.closing = False

    def cog_unload(self):
        self.closing = True

    def require_open(self, interaction):
        if self.closing:
            raise UserError("Napady są chwilowo niedostępne. Aktywne próby zapisują się w bazie.")
        require_module(interaction, "economy")

    def reserve(self, interaction):
        self.require_open(interaction)
        key = (interaction.guild_id, interaction.user.id)
        if key in self.busy:
            raise UserError("Twoja próba właśnie się aktualizuje. Poczekaj chwilę.")
        self.busy.add(key)
        return key

    async def show(self, interaction, *, edit=False, selected=None):
        key = self.reserve(interaction)
        try:
            if edit:
                await interaction.response.defer()
            else:
                await defer(interaction)
            self.require_open(interaction)
            current = self.store.overview(*key)["active"]
            await self.present(interaction, key, current, reveal=current is not None, selected=selected)
        finally:
            self.busy.discard(key)

    async def act(self, interaction, *, location=None, heist_id=None, step=None, choice=None, previous_stage=None):
        received_at = time.time()
        key = self.reserve(interaction)
        try:
            await interaction.response.defer()
            self.require_open(interaction)
            request_id = str(interaction.id)
            if location is not None:
                result = self.store.start(*key, location, request_id)
            elif choice is None:
                result = self.store.abandon(*key, heist_id, step, request_id, now=received_at)
            else:
                result = self.store.answer(*key, heist_id, step, choice, request_id, now=received_at)
            reveal = location is not None or result["stage"] != previous_stage
            await self.present(interaction, key, result, reveal=reveal)
        finally:
            self.busy.discard(key)

    async def present(self, interaction, key, result, *, reveal=False, selected=None):
        if result is not None:
            active = result["status"] == "active"
            remaining = result["expires_at"] - time.time() if active else None
            frames = heist_frames(result, reveal=reveal, remaining=remaining)
            # Allow time for the edit that makes the puzzle playable.
            budget = min(3.0, remaining - 1.5) if active else 3.0
            if frames and budget > 0:
                try:
                    async with asyncio.timeout(budget):
                        await animate_frames(interaction.edit_original_response, frames)
                except TimeoutError:
                    pass
        if self.closing:
            return
        overview = self.store.overview(*key)
        current = overview["active"]
        if current is not None:
            embed, view = round_embed(current), HeistRound(self, *key, current)
        else:
            if result is not None and result["status"] == "active":
                result = dict(result, status="expired", reward=0)
            selected = selected or (result["location"] if result else None)
            embed = menu_embed(overview, result, selected=selected)
            view = HeistMenu(self, *key, overview, selected)
        try:
            async with asyncio.timeout(8):
                await interaction.edit_original_response(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        except NETWORK_ERRORS as error:
            log_error(LOG, "Nie udało się pokazać zapisanego stanu napadu", error)


async def setup(bot):
    await bot.add_cog(Heists(bot))
