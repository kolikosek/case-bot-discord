"""Tournament registration, rosters and durable direct-message invitations."""
import asyncio
from contextlib import contextmanager
import logging
import time
import unicodedata

import discord

from utils.common import SafeModal, SafeView, UserError, defer, log_error, migrate, rate_check, reply, report_error
from utils.style import MUTED, SUCCESS, card


LOG = logging.getLogger("discordbot.tournament.teams")
INVITE_SECONDS = 30 * 60
TEAM_NAME_LIMIT = 36
NETWORK_ERRORS = (discord.HTTPException, OSError, TimeoutError)
SCHEMA = """
    CREATE TABLE tournament_teams (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
        captain_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        name_key TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        UNIQUE(id, tournament_id),
        UNIQUE(tournament_id, name_key)
    );
    CREATE TABLE tournament_team_members (
        tournament_id INTEGER NOT NULL,
        team_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        joined_at INTEGER NOT NULL,
        PRIMARY KEY(tournament_id, user_id),
        FOREIGN KEY(team_id, tournament_id) REFERENCES tournament_teams(id, tournament_id) ON DELETE CASCADE
    );
    CREATE INDEX tournament_roster ON tournament_team_members(team_id, joined_at, user_id);
    CREATE TABLE tournament_invites (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tournament_id INTEGER NOT NULL,
        team_id INTEGER NOT NULL,
        sender_id INTEGER NOT NULL,
        invitee_id INTEGER NOT NULL,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        message_id INTEGER UNIQUE,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending', 'accepted', 'declined', 'revoked', 'expired')),
        FOREIGN KEY(team_id, tournament_id) REFERENCES tournament_teams(id, tournament_id) ON DELETE CASCADE
    );
    CREATE UNIQUE INDEX tournament_pending_invite ON tournament_invites(team_id, invitee_id) WHERE status='pending';
"""


def safe(value):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(value))


def normalized_name(name):
    return " ".join(unicodedata.normalize("NFKC", name).split())


def registration_open(tournament, now=None):
    now = int(time.time()) if now is None else now
    return tournament["status"] == "signup" and now < tournament["signup_until"]


def check_channel_access(guild, channel_id, member):
    channel = guild.get_channel_or_thread(channel_id)
    if channel:
        permissions = channel.permissions_for(member)
        if permissions.view_channel and permissions.read_message_history:
            return
    raise UserError("Zawodnik musi mieć dostęp do kanału turnieju i jego historii wiadomości.")


def check_pending(invite, now):
    if invite["status"] != "pending" or invite["expires_at"] <= now:
        raise UserError("To zaproszenie już wygasło lub zostało obsłużone.")


class InvitationAction(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tournament-invite:(accept|decline):([0-9]{1,19})",
):
    def __init__(self, invite_id, decision):
        accepting = decision == "accept"
        super().__init__(discord.ui.Button(
            label="Dołącz do drużyny" if accepting else "Odrzuć",
            emoji="✅" if accepting else None,
            style=discord.ButtonStyle.success if accepting else discord.ButtonStyle.secondary,
            custom_id=f"tournament-invite:{decision}:{invite_id}",
        ))
        self.invite_id, self.decision = invite_id, decision

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match[2]), match[1])

    async def callback(self, interaction):
        if not await rate_check(interaction):
            return
        try:
            cog = interaction.client.get_cog("Tournaments")
            if cog is None:
                raise UserError("Zapisy turniejowe są chwilowo niedostępne.")
            await cog.teams.handle_invitation(interaction, self.invite_id, self.decision)
        except Exception as error:
            await report_error(interaction, error)


class NameTeam(SafeModal, title="Nazwa drużyny"):
    name_input = discord.ui.TextInput(label="Nazwa drużyny", min_length=1, max_length=TEAM_NAME_LIMIT,
                                      placeholder="Nazwa pojawi się w drabince turnieju")

    def __init__(self, panel):
        super().__init__(timeout=180)
        self.panel = panel

    async def on_submit(self, interaction):
        self.panel.check_owner(interaction)
        service = self.panel.service
        service.create_team(self.panel.tournament_id, self.panel.guild_id, interaction.user.id, self.name_input.value)
        await service.open(interaction, service.tournament(self.panel.tournament_id, self.panel.guild_id),
                           notice="✅ Utworzono drużynę. Zaproś zawodników z menu poniżej.")
        await service.refresh(self.panel.tournament_id)


class PlayerPicker(discord.ui.UserSelect):
    def __init__(self):
        super().__init__(placeholder="Wybierz zawodnika do zaproszenia", row=0)

    async def callback(self, interaction):
        panel = self.view
        target = self.values[0]
        await defer(interaction)
        member = await panel.service.member(interaction.guild, target.id)
        message = await panel.service.send_invitation(interaction, panel.tournament_id, member)
        await panel.service.open(interaction, panel.service.tournament(panel.tournament_id, panel.guild_id),
                                 notice=message)


class RemovePlayer(discord.ui.Select):
    def __init__(self, guild, player_ids):
        options = []
        for user_id in player_ids:
            member = guild.get_member(user_id)
            name = member.display_name if member else str(user_id)
            options.append(discord.SelectOption(label=name[:100], value=str(user_id)))
        super().__init__(placeholder="Usuń zawodnika ze składu", options=options, row=1)

    async def callback(self, interaction):
        panel = self.view
        # The store rechecks that the actor is still captain and the player is still on this team.
        panel.service.remove_player(panel.tournament_id, panel.guild_id, interaction.user.id, int(self.values[0]))
        await panel.service.update_panel(interaction, panel, notice="Zawodnik został usunięty ze składu.")
        await panel.service.refresh(panel.tournament_id)


class WithdrawInvite(discord.ui.Select):
    def __init__(self, guild, invitations):
        options = []
        for invite in invitations:
            member = guild.get_member(invite["invitee_id"])
            name = member.display_name if member else str(invite["invitee_id"])
            options.append(discord.SelectOption(label=name[:100], value=str(invite["id"])))
        super().__init__(placeholder="Cofnij oczekujące zaproszenie", options=options, row=3)

    async def callback(self, interaction):
        panel = self.view
        panel.service.withdraw(panel.tournament_id, panel.guild_id, interaction.user.id, int(self.values[0]))
        await panel.service.update_panel(interaction, panel, notice="Zaproszenie zostało wycofane.")


class RegistrationPanel(SafeView):
    def __init__(self, service, interaction, tournament, team):
        super().__init__(timeout=300)
        self.service = service
        self.guild_id, self.user_id = interaction.guild_id, interaction.user.id
        self.tournament_id = tournament["id"]
        if not registration_open(tournament):
            for button in (self.form_team, self.solo, self.leave_team):
                self.remove_item(button)
        elif team is None:
            self.remove_item(self.leave_team)
            if tournament["team_size"] == 1:
                self.remove_item(self.form_team)
            else:
                self.remove_item(self.solo)
        else:
            self.remove_item(self.solo)
            self.remove_item(self.form_team)
            if team["captain_id"] == self.user_id:
                players = service.members(team["id"])
                if len(players) < tournament["team_size"]:
                    self.add_item(PlayerPicker())
                others = [user_id for user_id in players if user_id != self.user_id]
                if others:
                    self.add_item(RemovePlayer(interaction.guild, others))
                invitations = service.pending_invites(team["id"])
                if invitations:
                    self.add_item(WithdrawInvite(interaction.guild, invitations))

    def check_owner(self, interaction):
        if interaction.guild_id != self.guild_id or interaction.user.id != self.user_id:
            raise UserError("Otwórz własny panel zapisów z karty turnieju.")

    async def interaction_check(self, interaction):
        self.check_owner(interaction)
        return await super().interaction_check(interaction)

    @discord.ui.button(label="Utwórz drużynę", emoji="👥", style=discord.ButtonStyle.success, row=2)
    async def form_team(self, interaction, button):
        self.service.check_open(self.service.tournament(self.tournament_id, self.guild_id))
        await interaction.response.send_modal(NameTeam(self))

    @discord.ui.button(label="Dołącz do turnieju", emoji="✅", style=discord.ButtonStyle.success, row=2)
    async def solo(self, interaction, button):
        self.service.create_team(self.tournament_id, self.guild_id, interaction.user.id,
                                 interaction.user.display_name, solo=True)
        await self.service.update_panel(interaction, self, notice="✅ Dołączono do turnieju.")
        await self.service.refresh(self.tournament_id)

    @discord.ui.button(label="Opuść skład", style=discord.ButtonStyle.danger, row=2)
    async def leave_team(self, interaction, button):
        view = LeaveTeam(self)
        embed = card("Turnieje", title="Opuścić drużynę?",
                     description="Jeśli jesteś kapitanem, funkcję przejmie najwcześniej zapisany zawodnik. "
                                 "Drużyna zniknie, jeśli nie zostanie w niej żaden gracz.")
        await reply(interaction, embed=embed, view=view)

    @discord.ui.button(label="Odśwież", emoji="🔄", row=2)
    async def refresh_panel(self, interaction, button):
        await self.service.update_panel(interaction, self)


class LeaveTeam(SafeView):
    def __init__(self, panel):
        super().__init__(timeout=90)
        self.panel = panel

    async def interaction_check(self, interaction):
        self.panel.check_owner(interaction)
        return await super().interaction_check(interaction)

    @discord.ui.button(label="Potwierdź opuszczenie", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        panel = self.panel
        panel.service.leave(panel.tournament_id, panel.guild_id, interaction.user.id)
        await panel.service.update_panel(interaction, panel, notice="Opuszczono skład.")
        await panel.service.refresh(panel.tournament_id)


class TournamentTeams:
    def __init__(self, bot):
        self.bot, self.db = bot, bot.db
        migrate(self.db, "tournament_teams", 1, SCHEMA)

    def load(self):
        self.bot.add_dynamic_items(InvitationAction)

    def unload(self):
        self.bot.remove_dynamic_items(InvitationAction)

    @contextmanager
    def transaction(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def tournament(self, tournament_id, guild_id):
        tournament = self.db.execute("SELECT * FROM tournaments WHERE id=? AND guild_id=?",
                                     (tournament_id, guild_id)).fetchone()
        if tournament is None:
            raise UserError("Ten turniej jest niedostępny.")
        return tournament

    @staticmethod
    def check_open(tournament, now=None):
        if not registration_open(tournament, now):
            raise UserError("Zapisy do tego turnieju są zamknięte.")

    def team_for(self, tournament_id, user_id):
        return self.db.execute("""
            SELECT team.* FROM tournament_teams team
            JOIN tournament_team_members m ON m.team_id=team.id
            WHERE m.tournament_id=? AND m.user_id=?
        """, (tournament_id, user_id)).fetchone()

    def members(self, team_id):
        return [row["user_id"] for row in self.db.execute("""
            SELECT user_id FROM tournament_team_members WHERE team_id=? ORDER BY joined_at, user_id
        """, (team_id,))]

    def counts(self, tournament):
        teams = self.db.execute("SELECT COUNT(*) FROM tournament_teams WHERE tournament_id=?",
                                (tournament["id"],)).fetchone()[0]
        return teams, len(self.complete_teams(tournament))

    def complete_teams(self, tournament):
        return self.db.execute("""
            SELECT team.* FROM tournament_teams team
            JOIN tournament_team_members m ON m.team_id=team.id
            WHERE team.tournament_id=? GROUP BY team.id HAVING COUNT(*)=?
            ORDER BY team.created_at, team.id
        """, (tournament["id"], tournament["team_size"])).fetchall()

    def name_taken(self, tournament_id, key):
        return self.db.execute("SELECT 1 FROM tournament_teams WHERE tournament_id=? AND name_key=?",
                               (tournament_id, key)).fetchone() is not None

    def create_team(self, tournament_id, guild_id, user_id, name, *, solo=False):
        now = int(time.time())
        with self.transaction():
            tournament = self.tournament(tournament_id, guild_id)
            self.check_open(tournament, now)
            if solo != (tournament["team_size"] == 1):
                raise UserError("W tym turnieju obowiązuje inny format zapisów.")
            if self.team_for(tournament_id, user_id):
                raise UserError("Masz już skład w tym turnieju.")
            if self.counts(tournament)[0] >= tournament["team_limit"]:
                raise UserError("Limit zgłoszeń został osiągnięty. Możesz jeszcze przyjąć zaproszenie do istniejącego składu.")
            name = normalized_name(name)
            if solo:
                name = name[:TEAM_NAME_LIMIT] or "Gracz"
                base = name
                counter = 2
                while self.name_taken(tournament_id, name.casefold()):
                    suffix = f" #{counter}"
                    name = f"{base[:TEAM_NAME_LIMIT - len(suffix)]}{suffix}"
                    counter += 1
            elif not 1 <= len(name) <= TEAM_NAME_LIMIT:
                raise UserError(f"Wpisz nazwę od 1 do {TEAM_NAME_LIMIT} znaków.")
            elif self.name_taken(tournament_id, name.casefold()):
                raise UserError("Ta nazwa jest już zajęta w tym turnieju.")
            team_id = self.db.execute("""
                INSERT INTO tournament_teams(tournament_id, captain_id, name, name_key, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (tournament_id, user_id, name, name.casefold(), now)).lastrowid
            self.db.execute("INSERT INTO tournament_team_members VALUES (?, ?, ?, ?)",
                            (tournament_id, team_id, user_id, now))
            self.release_other_invites(tournament_id, user_id)

    def leave(self, tournament_id, guild_id, user_id):
        with self.transaction():
            self.check_open(self.tournament(tournament_id, guild_id))
            team = self.team_for(tournament_id, user_id)
            if team is None:
                raise UserError("Nie masz składu do opuszczenia.")
            team_id = team["id"]
            self.db.execute("DELETE FROM tournament_team_members WHERE tournament_id=? AND user_id=?",
                            (tournament_id, user_id))
            remaining = self.members(team_id)
            if not remaining:
                self.db.execute("DELETE FROM tournament_teams WHERE id=?", (team_id,))
            elif team["captain_id"] == user_id:
                self.db.execute("UPDATE tournament_teams SET captain_id=? WHERE id=?", (remaining[0], team_id))
                self.db.execute("UPDATE tournament_invites SET status='revoked' WHERE team_id=? AND status='pending'",
                                (team_id,))

    def remove_player(self, tournament_id, guild_id, captain_id, player_id):
        with self.transaction():
            self.check_open(self.tournament(tournament_id, guild_id))
            team = self.team_for(tournament_id, captain_id)
            if team is None or team["captain_id"] != captain_id or player_id == captain_id:
                raise UserError("Skład może zmienić jego kapitan.")
            removed = self.db.execute("DELETE FROM tournament_team_members WHERE team_id=? AND user_id=?",
                                      (team["id"], player_id)).rowcount
            if not removed:
                raise UserError("Tego zawodnika nie ma już w Twojej drużynie.")

    def pending_invites(self, team_id, now=None):
        now = int(time.time()) if now is None else now
        return self.db.execute("""
            SELECT * FROM tournament_invites WHERE team_id=? AND status='pending' AND expires_at>?
            ORDER BY id
        """, (team_id, now)).fetchall()

    def create_invitation(self, tournament_id, guild_id, sender_id, invitee_id):
        now = int(time.time())
        with self.transaction():
            tournament = self.tournament(tournament_id, guild_id)
            self.check_open(tournament, now)
            team = self.team_for(tournament_id, sender_id)
            if team is None or team["captain_id"] != sender_id:
                raise UserError("Zaproszenia może wysyłać wyłącznie kapitan drużyny.")
            if sender_id == invitee_id:
                raise UserError("Jesteś już kapitanem tej drużyny.")
            if self.team_for(tournament_id, invitee_id):
                raise UserError("Ten zawodnik ma już skład w tym turnieju.")
            capacity = tournament["team_size"] - len(self.members(team["id"]))
            if capacity < 1:
                raise UserError("Twój skład jest już pełny.")
            self.db.execute("""UPDATE tournament_invites SET status='expired'
                              WHERE team_id=? AND status='pending' AND expires_at<=?""", (team["id"], now))
            pending = self.pending_invites(team["id"], now)
            if any(row["invitee_id"] == invitee_id for row in pending):
                raise UserError("Ten zawodnik ma już aktualne zaproszenie od Twojej drużyny.")
            if len(pending) >= capacity:
                raise UserError("Trwają już zaproszenia na wszystkie wolne miejsca.")
            expires_at = min(tournament["signup_until"], now + INVITE_SECONDS)
            invite_id = self.db.execute("""
                INSERT INTO tournament_invites(tournament_id, team_id, sender_id, invitee_id, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (tournament_id, team["id"], sender_id, invitee_id, now, expires_at)).lastrowid
        return self.invitation(invite_id), tournament, team

    def invitation(self, invite_id):
        row = self.db.execute("""
            SELECT i.*, t.guild_id FROM tournament_invites i
            JOIN tournaments t ON t.id=i.tournament_id WHERE i.id=?
        """, (invite_id,)).fetchone()
        if row is None:
            raise UserError("Zaproszenie jest już nieaktualne.")
        return row

    def withdraw(self, tournament_id, guild_id, captain_id, invite_id):
        with self.transaction():
            self.check_open(self.tournament(tournament_id, guild_id))
            team = self.team_for(tournament_id, captain_id)
            if team is None or team["captain_id"] != captain_id:
                raise UserError("Zaproszenia może cofać wyłącznie kapitan drużyny.")
            revoked = self.db.execute("""
                UPDATE tournament_invites SET status='revoked'
                WHERE id=? AND team_id=? AND status='pending' AND expires_at>?
            """, (invite_id, team["id"], int(time.time()))).rowcount
            if not revoked:
                raise UserError("To zaproszenie już nie oczekuje na odpowiedź.")

    def decide(self, invite_id, user_id, decision):
        now = int(time.time())
        with self.transaction():
            invite = self.invitation(invite_id)
            if invite["invitee_id"] != user_id:
                raise UserError("To zaproszenie jest przeznaczone dla innego zawodnika.")
            check_pending(invite, now)
            tournament = self.tournament(invite["tournament_id"], invite["guild_id"])
            self.check_open(tournament, now)
            team_id, tournament_id = invite["team_id"], invite["tournament_id"]
            if decision == "accept":
                if self.team_for(tournament_id, user_id):
                    raise UserError("Masz już skład. Opuść go, zanim przyjmiesz następne zaproszenie.")
                if len(self.members(team_id)) >= tournament["team_size"]:
                    raise UserError("Drużyna ma już pełny skład.")
                self.db.execute("INSERT INTO tournament_team_members VALUES (?, ?, ?, ?)",
                                (tournament_id, team_id, user_id, now))
                self.release_other_invites(tournament_id, user_id, invite_id)
            self.db.execute("UPDATE tournament_invites SET status=? WHERE id=?",
                            ("accepted" if decision == "accept" else "declined", invite_id))
            team_name = self.db.execute("SELECT name FROM tournament_teams WHERE id=?", (team_id,)).fetchone()["name"]
        return tournament, team_name

    def release_other_invites(self, tournament_id, user_id, except_id=0):
        self.db.execute("""UPDATE tournament_invites SET status='revoked'
                           WHERE tournament_id=? AND invitee_id=? AND status='pending' AND id<>?""",
                        (tournament_id, user_id, except_id))

    async def member(self, guild, user_id, *, confirm=False):
        if guild is None:
            raise UserError("Turniej jest chwilowo niedostępny. Spróbuj ponownie za chwilę.")
        try:
            member = None if confirm else guild.get_member(user_id)
            if member is None:
                member = await guild.fetch_member(user_id)
        except discord.NotFound as error:
            raise UserError("Ten zawodnik musi należeć do serwera turnieju.") from error
        if member.bot:
            raise UserError("Do turnieju mogą dołączyć tylko gracze.")
        return member

    async def send_invitation(self, interaction, tournament_id, target):
        tournament = self.tournament(tournament_id, interaction.guild_id)
        check_channel_access(interaction.guild, tournament["channel_id"], target)
        invite, tournament, team = self.create_invitation(tournament_id, interaction.guild_id,
                                                          interaction.user.id, target.id)
        view = discord.ui.View(timeout=None)
        for decision in ("accept", "decline"):
            view.add_item(InvitationAction(invite["id"], decision))
        embed = card("Turnieje", title="✉️ Zaproszenie do drużyny",
                     description=f"<@{interaction.user.id}> zaprasza Cię do **{safe(team['name'])}**.")
        embed.add_field(name="Turniej", value=safe(tournament["name"]), inline=False)
        embed.add_field(name="Serwer", value=safe(interaction.guild.name))
        embed.add_field(name="Wygasa", value=f"<t:{invite['expires_at']}:R>")
        try:
            async with asyncio.timeout(10):
                message = await target.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.NotFound) as error:
            with self.db:
                self.db.execute("UPDATE tournament_invites SET status='revoked' WHERE id=? AND status='pending'",
                                (invite["id"],))
            raise UserError("Discord nie dostarczył zaproszenia. Poproś zawodnika o włączenie PV od członków serwera.") from error
        except NETWORK_ERRORS as error:
            log_error(LOG, "Nie udało się potwierdzić wysłania zaproszenia turniejowego", error)
            raise UserError("Discord nie potwierdził wysłania. Poproś zawodnika o sprawdzenie PV.") from error
        finally:
            view.stop()
        with self.db:
            self.db.execute("UPDATE tournament_invites SET message_id=? WHERE id=?", (message.id, invite["id"]))
        return f"✉️ Zaproszenie wysłane do <@{target.id}>. Wygasa <t:{invite['expires_at']}:R>."

    async def handle_invitation(self, interaction, invite_id, decision):
        invite = self.invitation(invite_id)
        message = interaction.message
        if (interaction.guild_id is not None or interaction.user.id != invite["invitee_id"] or message is None
                or message.author.id != self.bot.user.id or invite["message_id"] not in (None, message.id)):
            raise UserError("Użyj zaproszenia wysłanego do Ciebie na PV.")
        check_pending(invite, int(time.time()))
        tournament = self.tournament(invite["tournament_id"], invite["guild_id"])
        self.check_open(tournament)
        await defer(interaction)
        if decision == "accept":
            guild = self.bot.get_guild(invite["guild_id"])
            member = await self.member(guild, interaction.user.id, confirm=True)
            check_channel_access(guild, tournament["channel_id"], member)
        tournament, name = self.decide(invite_id, interaction.user.id, decision)
        if decision == "accept":
            url = f"https://discord.com/channels/{tournament['guild_id']}/{tournament['channel_id']}/{tournament['message_id']}"
            notice = f"✅ Dołączono do **{safe(name)}**. [Otwórz turniej]({url})."
        else:
            notice = "Zaproszenie zostało odrzucone."
        await reply(interaction, notice)
        try:
            async with asyncio.timeout(5):
                await message.edit(view=None)
        except NETWORK_ERRORS as error:
            log_error(LOG, "Nie udało się wyłączyć przycisków zaproszenia turniejowego", error)
        if decision == "accept":
            await self.refresh(tournament["id"])

    async def refresh(self, tournament_id):
        cog = self.bot.get_cog("Tournaments")
        if cog:
            try:
                await cog.refresh_signup(tournament_id)
            except NETWORK_ERRORS as error:
                log_error(LOG, "Nie udało się odświeżyć karty zapisów", error)

    async def member_departed(self, guild_id, user_id):
        rows = self.db.execute("""
            SELECT t.id FROM tournaments t JOIN tournament_team_members m ON m.tournament_id=t.id
            WHERE t.guild_id=? AND t.status='signup' AND t.signup_until>? AND m.user_id=?
        """, (guild_id, int(time.time()), user_id)).fetchall()
        changed = []
        for row in rows:
            try:
                self.leave(row["id"], guild_id, user_id)
            except UserError:
                continue
            changed.append(row["id"])
        for tournament_id in changed:
            await self.refresh(tournament_id)

    def panel(self, interaction, tournament, notice=None):
        team = self.team_for(tournament["id"], interaction.user.id)
        view = RegistrationPanel(self, interaction, tournament, team)
        active = registration_open(tournament)
        title = f"👥 {safe(team['name'])}" if team else "📝 Zapisy do turnieju"
        embed = card("Turnieje", title=title, description=notice, colour=SUCCESS if team else None)
        if active:
            embed.add_field(name="Koniec zapisów", value=f"<t:{tournament['signup_until']}:F>")
        else:
            embed.add_field(name="Zapisy", value="Zamknięte")
            embed.colour = MUTED
        if team:
            players = self.members(team["id"])
            captain = team["captain_id"]
            roster = [f"<@{user_id}>" + (" · kapitan" if user_id == captain else "") for user_id in players]
            embed.add_field(name=f"Skład · {len(players)}/{tournament['team_size']}",
                            value="\n".join(roster), inline=False)
            if not active and len(players) < tournament["team_size"]:
                embed.set_footer(text="Skład jest niepełny i nie bierze udziału w drabince.")
            if active and interaction.user.id == captain:
                invites = self.pending_invites(team["id"])
                if invites:
                    embed.add_field(name="Oczekujące zaproszenia", inline=False, value="\n".join(
                        f"<@{row['invitee_id']}> · wygasa <t:{row['expires_at']}:R>" for row in invites))
                if len(players) < tournament["team_size"]:
                    embed.set_footer(text="Drużyna trafi do drabinki po zebraniu pełnego składu.")
        elif active:
            embed.add_field(name="Jak dołączyć", inline=False, value="Kliknij przycisk poniżej." if tournament["team_size"] == 1
                            else "Utwórz drużynę albo przyjmij zaproszenie, które kapitan wyśle Ci na PV.")
        else:
            embed.add_field(name="Twój udział", value="Nie masz drużyny w tym turnieju.", inline=False)
        return embed, view

    async def open(self, interaction, tournament, *, notice=None):
        if (interaction.guild_id != tournament["guild_id"] or getattr(interaction.user, "bot", False)):
            raise UserError("Zapisy są dostępne dla graczy na serwerze turnieju.")
        embed, view = self.panel(interaction, tournament, notice)
        await reply(interaction, embed=embed, view=view)

    async def update_panel(self, interaction, panel, *, notice=None):
        tournament = self.tournament(panel.tournament_id, panel.guild_id)
        embed, view = self.panel(interaction, tournament, notice)
        await interaction.response.edit_message(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
