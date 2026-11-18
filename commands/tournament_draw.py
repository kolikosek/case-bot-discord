"""Public announcement and persistent control for an odd-team draw."""
import discord

from utils.common import SafeView, UserError, admin, defer, reply
from utils.style import DANGER, SUCCESS, WARNING, card
from .tournament_info import SECTION, escape_text, team_label


def draw_embed(tournament, *, entries, bye_count, bye_names):
    title = f"🎲 Losowanie drabinki · {team_label(tournament['name'], 80)}"
    if tournament["status"] == "cancelled":
        embed = card(SECTION, title=title, description="Turniej odwołano.", colour=DANGER)
        if tournament["cancel_reason"]:
            embed.add_field(name="Powód", value=escape_text(tournament["cancel_reason"])[:800], inline=False)
    elif tournament["draw_status"] == "pending":
        embed = card(
            SECTION, title=title, colour=WARNING,
            description=("Zapisy zamknięte. Zgłosiła się nieparzysta liczba pełnych drużyn. "
                         "Bot wylosuje pary i wskaże drużyny, które awansują bez rozegrania pierwszego meczu."
                         "\n\nAdministrator uruchamia losowanie przyciskiem poniżej."),
        )
    else:
        embed = card(SECTION, title=title, description="Pary zostały rozlosowane.", colour=SUCCESS)
        if tournament["draw_actor_id"]:
            embed.add_field(name="Losowanie uruchomił", value=f"<@{tournament['draw_actor_id']}>", inline=False)
        names = [team_label(name, 50) for name in bye_names]
        for offset in range(0, len(names), 8):
            embed.add_field(name="Wolny los · awans do kolejnej rundy" if offset == 0 else "Wolny los · cd.",
                            value="\n".join(names[offset:offset + 8]), inline=False)
        if tournament["bracket_message_id"]:
            url = (f"https://discord.com/channels/{tournament['guild_id']}/{tournament['channel_id']}/"
                   f"{tournament['bracket_message_id']}")
            embed.add_field(name="Drabinka", value=f"[Zobacz pary meczów]({url})", inline=False)
    embed.add_field(name="Pełne drużyny", value=str(entries))
    embed.add_field(name="Wolne losy", value=str(bye_count))
    embed.set_footer(text=f"Turniej #{tournament['id']}")
    return embed


class TournamentDrawView(SafeView):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Rozpocznij losowanie", emoji="🎲", style=discord.ButtonStyle.primary,
                       custom_id="tournament:draw:v1")
    async def draw(self, interaction, button):
        if interaction.guild_id is None or interaction.message is None:
            raise UserError("Otwórz ogłoszenie losowania na serwerze.")
        if not admin(interaction):
            raise UserError("Losowanie może rozpocząć administrator serwera.")
        tournament = self.cog.store.from_draw_message(interaction.guild_id, interaction.message.id)
        if tournament["channel_id"] != interaction.channel_id:
            raise UserError("Otwórz aktualne ogłoszenie losowania turnieju.")
        await defer(interaction)
        published = await self.cog.draw_bracket(interaction, tournament["id"])
        notice = ("✅ Losowanie zapisane. Wyniki są na kanale turnieju." if published else
                  "✅ Losowanie zapisane. Bot ponowi publikację wyników.")
        await reply(interaction, notice)
