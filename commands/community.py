"""Server guide and private overview of a member's outstanding activity."""
import time

import discord
from discord import app_commands
from discord.ext import commands

from utils.common import SafeView, UserError, admin, has_role, migrate, reply
from utils.style import SUCCESS, card
from .help_menu import HelpView


OVERVIEW_LIMIT = 5

TICKETS = """
    SELECT t.channel_id, t.controls_id AS message_id, t.number,
           COALESCE(c.label, 'Zgłoszenie') AS category
    FROM tickets t LEFT JOIN ticket_categories c
      ON c.guild_id=t.guild_id AND c.cat_key=t.cat_key
    WHERE t.guild_id=? AND t.status='open' AND
          (t.author_id=? OR EXISTS (
              SELECT 1 FROM ticket_participants p WHERE p.ticket_id=t.id AND p.user_id=?
          ))
    ORDER BY t.id DESC
"""
BATTLES = """
    SELECT b.channel_id, b.message_id, b.id, b.expires_at
    FROM case_battles b JOIN case_battle_players p ON p.battle_id=b.id
    WHERE b.guild_id=? AND p.user_id=? AND b.status='waiting' AND b.expires_at>?
      AND b.message_id IS NOT NULL
    ORDER BY b.expires_at, b.id
"""
ANNOUNCEMENTS = """
    SELECT c.channel_id, c.message_id, c.emoji,
           COALESCE(m.grace_deadline, c.read_deadline) AS deadline
    FROM ack_campaigns c JOIN ack_members m ON m.campaign_id=c.id
    WHERE c.guild_id=? AND m.user_id=? AND c.status='active'
      AND m.status IN ('pending', 'reminded')
    ORDER BY deadline, c.id
"""


def discord_link(guild_id, channel_id, message_id=None):
    url = f"https://discord.com/channels/{guild_id}/{channel_id}"
    return f"{url}/{message_id}" if message_id else url


def viewable(guild, member, channel_id, *, history=False):
    channel = guild.get_channel_or_thread(channel_id) if channel_id else None
    if channel is None:
        return False
    permissions = channel.permissions_for(member)
    if isinstance(channel, discord.Thread) and channel.is_private() and not permissions.manage_threads:
        if channel.get_member(member.id) is None:
            return False
    return permissions.view_channel and (not history or permissions.read_message_history)


def overview_page(db, guild, member, *, page=0, now=None):
    now = int(time.time()) if now is None else now
    embed = card("Mój serwer", title="📌 Twoje sprawy",
                 description="Tutaj znajdziesz sprawy, które czekają na Ciebie na tym serwerze.")
    has_more = False
    categories = (
        ("tickets", "🎫 Otwarte zgłoszenia", TICKETS, (guild.id, member.id, member.id)),
        ("battles", "⚔️ Bitwy w poczekalni", BATTLES, (guild.id, member.id, now)),
        ("announcements", "📣 Ogłoszenia do potwierdzenia", ANNOUNCEMENTS, (guild.id, member.id)),
    )
    for category, heading, sql, params in categories:
        lines = []
        skipped = 0
        for row in db.execute(sql, params):
            channel_id, message_id = row["channel_id"], row["message_id"]
            if not viewable(guild, member, channel_id, history=category != "tickets"):
                continue
            if skipped < page * OVERVIEW_LIMIT:
                skipped += 1
                continue
            if len(lines) == OVERVIEW_LIMIT:
                has_more = True
                break
            if category == "tickets":
                label = f"Zgłoszenie #{row['number']}"
                details = f" · {discord.utils.escape_markdown(row['category'][:45])}"
                if not viewable(guild, member, channel_id, history=True):
                    message_id = None
            elif category == "battles":
                label = f"Bitwa #{row['id']}"
                details = f" · zapisy do <t:{row['expires_at']}:t> (<t:{row['expires_at']}:R>)"
            else:
                label = "Otwórz ogłoszenie"
                details = f" · reakcja {row['emoji'][:64]} · termin <t:{row['deadline']}:R>"
            lines.append(f"[{label}]({discord_link(guild.id, channel_id, message_id)}){details}")
        embed.add_field(name=heading, value="\n".join(lines) or "Brak.", inline=False)
    if page or has_more:
        embed.set_footer(text=f"Strona {page + 1}")
    return embed, has_more


class MemberView(SafeView):
    def __init__(self, interaction):
        super().__init__(timeout=300)
        self.guild_id, self.user_id = interaction.guild_id, interaction.user.id

    async def interaction_check(self, interaction):
        if interaction.guild_id != self.guild_id or interaction.user.id != self.user_id:
            raise UserError("Otwórz własny panel.")
        return await super().interaction_check(interaction)


class OverviewView(MemberView):
    def __init__(self, db, interaction):
        super().__init__(interaction)
        self.db = db
        self.page = 0

    def render(self, interaction):
        embed, has_more = overview_page(self.db, interaction.guild, interaction.user, page=self.page)
        self.previous.disabled = self.page == 0
        self.next.disabled = not has_more
        return embed

    @discord.ui.button(label="Poprzednia", emoji="◀️")
    async def previous(self, interaction, button):
        self.page = max(0, self.page - 1)
        await interaction.response.edit_message(embed=self.render(interaction), view=self)

    @discord.ui.button(label="Następna", emoji="▶️")
    async def next(self, interaction, button):
        self.page += 1
        await interaction.response.edit_message(embed=self.render(interaction), view=self)


class GuideView(MemberView):
    def __init__(self, cog, interaction, *, entry=False):
        super().__init__(interaction)
        self.cog = cog
        if entry:
            self.remove_item(self.help)
            self.remove_item(self.notifications)
        else:
            self.remove_item(self.open_guide)

    def link(self, label, url, emoji):
        self.add_item(discord.ui.Button(label=label, url=url, emoji=emoji, row=1))

    @discord.ui.button(label="Przejdź do przewodnika", emoji="🧭", style=discord.ButtonStyle.primary)
    async def open_guide(self, interaction, button):
        await self.cog.show_guide(interaction, verified=True)

    @discord.ui.button(label="Pomoc i komendy", emoji="❔", style=discord.ButtonStyle.primary, row=0)
    async def help(self, interaction, button):
        guide = HelpView(self.cog.bot, interaction)
        await reply(interaction, embed=guide.embed(), view=guide)

    @discord.ui.button(label="Powiadomienia o ekipach", emoji="🔔", row=0)
    async def notifications(self, interaction, button):
        await self.cog.bot.get_cog("LookingForGroup").notifications(interaction)


class Community(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        migrate(bot.db, "community", 1, """
            CREATE TABLE community_guide (
                guild_id INTEGER PRIMARY KEY,
                rules_channel_id INTEGER NOT NULL
            );
        """)

    def rules_channel(self, guild):
        row = self.bot.db.execute(
            "SELECT rules_channel_id FROM community_guide WHERE guild_id=?", (guild.id,)
        ).fetchone()
        channel = guild.get_channel(row["rules_channel_id"]) if row else None
        return channel or guild.rules_channel

    def after_verification_view(self, interaction):
        return GuideView(self, interaction, entry=True)

    async def show_guide(self, interaction, *, verified=False):
        guild, member = interaction.guild, interaction.user
        verification = self.bot.get_cog("Verification").settings(guild.id)
        role_id = verification["role_id"] if verification is not None and verification["enabled"] else None
        if role_id and guild.get_role(role_id) and not verified and not has_role(interaction, role_id) and not admin(interaction):
            view = discord.ui.View()
            if viewable(guild, member, verification["channel_id"], history=True):
                view.add_item(discord.ui.Button(label="Otwórz weryfikację", emoji="🔐",
                              url=discord_link(guild.id, verification["channel_id"], verification["message_id"])))
            embed = card("Przewodnik", title="👋 Witaj na serwerze",
                         description="Najpierw ukończ weryfikację. Po nadaniu roli otworzy się dostęp do przewodnika.")
            if not view.children:
                embed.description += " Jeśli nie widzisz panelu weryfikacji, skontaktuj się z administracją."
            await reply(interaction, embed=embed, view=view if view.children else None)
            return

        view = GuideView(self, interaction)
        embed = card("Przewodnik", title=f"🧭 Zaczynamy na {guild.name}",
                     description="Wybierz, co chcesz zrobić na serwerze.", colour=SUCCESS)
        rules = self.rules_channel(guild)
        if rules and viewable(guild, member, rules.id, history=True):
            view.link("Zasady", discord_link(guild.id, rules.id), "📜")
        lfg = self.bot.get_cog("LookingForGroup")
        settings = lfg.get_settings(guild.id)
        if settings and viewable(guild, member, settings["channel_id"]):
            view.link("Tablica ekip", discord_link(guild.id, settings["channel_id"]), "🎮")
        if self.bot.settings(guild.id)["tickets_enabled"]:
            panels = self.bot.db.execute(
                "SELECT channel_id,message_id FROM ticket_panels WHERE guild_id=? ORDER BY message_id DESC",
                (guild.id,),
            )
            panel = next((row for row in panels if viewable(guild, member, row["channel_id"], history=True)), None)
            if panel:
                view.link("Otwórz zgłoszenie", discord_link(guild.id, panel["channel_id"], panel["message_id"]), "🎫")
        embed.add_field(name="🎮 Znajdź ekipę", value="Użyj `/gramy`, aby zebrać drużynę do CS2.", inline=False)
        embed.add_field(name="📅 Wydarzenia i turnieje", value="Terminy i zapisy znajdziesz w `/wydarzenia lista` lub `/turniej lista`.", inline=False)
        embed.add_field(name="📌 Sprawdź swoje sprawy", value="`/moje` pokaże Twoje zgłoszenia, bitwy i ogłoszenia.", inline=False)
        await reply(interaction, embed=embed, view=view)

    @app_commands.command(description="Otwórz przewodnik po serwerze, zasadach i powiadomieniach")
    @app_commands.guild_only()
    async def start(self, interaction: discord.Interaction):
        await self.show_guide(interaction)

    @app_commands.command(description="Sprawdź swoje zgłoszenia, poczekalnie bitew i ogłoszenia do potwierdzenia")
    @app_commands.guild_only()
    async def moje(self, interaction: discord.Interaction):
        view = OverviewView(self.bot.db, interaction)
        embed = view.render(interaction)
        await reply(interaction, embed=embed, view=view if not view.next.disabled else None)

    @app_commands.command(name="start-ustawienia", description="Ustaw kanał zasad wyświetlany w przewodniku")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(kanal_zasad="Kanał z zasadami serwera", domyslny="Użyj kanału zasad z ustawień Discorda")
    async def configure(self, interaction: discord.Interaction, kanal_zasad: discord.TextChannel | None = None,
                        domyslny: bool = False):
        if not admin(interaction):
            raise UserError("Przewodnik konfiguruje administrator serwera.")
        guild = interaction.guild
        if kanal_zasad is not None and domyslny:
            raise UserError("Wybierz kanał lub powrót do ustawień Discorda.")
        with self.bot.db:
            if domyslny:
                self.bot.db.execute("DELETE FROM community_guide WHERE guild_id=?", (guild.id,))
            elif kanal_zasad is not None:
                self.bot.db.execute("""INSERT INTO community_guide VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET rules_channel_id=excluded.rules_channel_id""",
                                    (guild.id, kanal_zasad.id))
        channel = self.rules_channel(guild)
        await reply(interaction, f"📜 Kanał zasad w `/start` — {channel.mention}." if channel else
                    "📜 Wskaż kanał zasad opcją `kanal_zasad`.")


async def setup(bot):
    await bot.add_cog(Community(bot))
