import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from commands.tournament_ui import EditFormat, EditTournament, TournamentAdminView
from commands.tournaments import Tournaments
from utils.common import UserError
from utils.config import open_database


class TournamentFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.cog = Tournaments(SimpleNamespace(db=self.db))
        self.now = int(time.time())
        self.cog.store.clock = lambda: self.now
        self.cog.match.publish = AsyncMock(return_value=True)
        self.cog.sync_public = AsyncMock(return_value=True)
        self.cog.lobby.ensure = AsyncMock(return_value=None)
        self.cog.lobby.close = AsyncMock()
        self.cog.readiness.prepare = AsyncMock(side_effect=lambda tournament, match, manual=False:
                                               self.cog.readiness.ensure_checkin(match, manual=manual))
        self.cog.readiness.close = AsyncMock()

    def create(self, teams):
        self.cog.store.set_maps(1, ["Mirage"])
        event = self.cog.store.create(1, 10, 99, "Puchar", 1, 1, self.now + 120, self.now + 90,
                                      teams, 300, True)
        for user_id in range(100, 100 + teams):
            self.cog.teams.create_team(event["id"], 1, user_id, f"Zawodnik {user_id}", solo=True)
        return event

    def finalize(self, tournament_id, match_id):
        with self.db:
            self.db.execute("UPDATE tournament_matches SET message_id=? WHERE id=?", (20 + match_id, match_id))
        interaction = SimpleNamespace(guild_id=1, channel_id=10, message=SimpleNamespace(id=20 + match_id),
                                      user=SimpleNamespace(id=99, bot=False),
                                      permissions=SimpleNamespace(administrator=True))
        for action in ("a", "finish"):
            match = self.cog.bracket.get(tournament_id, match_id)
            self.cog.match.action(interaction, tournament_id, match_id, match["revision"], action, None)

    def confirm_both(self, match_id):
        with self.db:
            self.db.execute("UPDATE tournament_checkin SET confirmed_a=1,confirmed_b=1 WHERE match_id=?", (match_id,))

    async def test_odd_roster_waits_for_an_admin_draw_and_records_one_bye(self):
        event_id = self.create(3)["id"]
        messages = {}

        async def send(**data):
            message = SimpleNamespace(id=50 + len(messages), edit=AsyncMock(), initial=data)
            messages[message.id] = message
            return message

        channel = SimpleNamespace(send=send, get_partial_message=messages.__getitem__)
        self.cog.bot.get_partial_messageable = lambda channel_id, guild_id: channel
        self.cog.sync_public = Tournaments.sync_public.__get__(self.cog)
        await self.cog.close_signup(1, event_id)
        waiting = self.cog.store.get(1, event_id)
        self.assertEqual((waiting["status"], waiting["draw_status"]), ("scheduled", "pending"))
        notice = messages[waiting["draw_message_id"]]
        self.assertIsNone(waiting["bracket_message_id"])
        self.assertIn("nieparzysta liczba pełnych drużyn", notice.initial["embed"].description)
        self.assertEqual(notice.initial["view"].draw.custom_id, "tournament:draw:v1")
        self.assertEqual(self.cog.bracket.matches(event_id), [])
        self.now = waiting["starts_at"]
        self.assertFalse(await self.cog.start_due(waiting))
        self.cog.readiness.prepare.assert_not_awaited()

        interaction = SimpleNamespace(guild_id=1, channel_id=10, message=notice, user=SimpleNamespace(id=99),
                                      permissions=SimpleNamespace(administrator=False))
        with self.assertRaises(UserError):
            await self.cog.draw_bracket(interaction, event_id)
        self.assertEqual(self.cog.bracket.matches(event_id), [])

        interaction.permissions.administrator = True
        self.cog = Tournaments(self.cog.bot)
        with patch("commands.tournament_draw.defer", new_callable=AsyncMock), \
             patch("commands.tournament_draw.reply", new_callable=AsyncMock):
            await self.cog.draw_panel.draw.callback(interaction)
        drawn = self.cog.store.get(1, event_id)
        self.assertEqual(drawn["draw_status"], "done")
        self.assertEqual(drawn["draw_message_id"], notice.id)
        result = notice.edit.await_args.kwargs
        self.assertIsNone(result["view"])
        snapshot = [dict(match) for match in self.cog.bracket.matches(event_id)]
        self.assertEqual(len(snapshot), 3)
        byes = [match for match in snapshot if match["status"] == "bye"]
        self.assertEqual(len(byes), 1)
        winner = self.cog.team_names(event_id)[byes[0]["winner_id"]]
        self.assertIn(winner, next(field.value for field in result["embed"].fields if field.name.startswith("Wolny los")))
        with self.assertRaises(UserError):
            await self.cog.draw_bracket(interaction, event_id)
        self.assertEqual([dict(match) for match in self.cog.bracket.matches(event_id)], snapshot)

    async def test_two_matches_can_play_and_third_starts_after_a_slot_frees(self):
        event = self.create(8)
        event_id = event["id"]
        await self.cog.close_signup(1, event_id)
        first, second, third, *_ = self.cog.bracket.matches(event_id)
        self.now = first["scheduled_at"]
        self.assertFalse(await self.cog.start_due(self.cog.store.by_id(event_id)))
        self.confirm_both(second["id"])
        self.assertTrue(await self.cog.start_due(self.cog.store.by_id(event_id)))
        self.assertEqual([row["id"] for row in self.cog.bracket.active(event_id)], [second["id"]])
        self.assertIsNone(await self.cog.start_match(1, event_id, first["id"]))
        self.confirm_both(first["id"])
        await self.cog.try_ready(event_id, first["id"])
        self.assertEqual({row["id"] for row in self.cog.bracket.active(event_id)}, {first["id"], second["id"]})

        member_id = self.cog.match.teams(second)[0]["captain_id"]
        channel = SimpleNamespace(permissions_for=lambda _: SimpleNamespace(view_channel=True))
        interaction = SimpleNamespace(guild_id=1, user=SimpleNamespace(id=member_id),
                                      guild=SimpleNamespace(get_channel=lambda _: channel),
                                      permissions=SimpleNamespace(administrator=False))
        with patch.object(self.cog.lobby, "thread_id", side_effect=lambda match_id: 200 + match_id), \
             patch("commands.tournaments.reply", new_callable=AsyncMock) as send:
            await self.cog.panel.callback(self.cog, interaction, event_id)
        links = [item.url for item in send.await_args.kwargs["view"].children if item.url]
        self.assertEqual(links, [f"https://discord.com/channels/1/{200 + second['id']}"])

        self.now = third["scheduled_at"]
        self.assertFalse(await self.cog.start_due(self.cog.store.by_id(event_id)))
        self.confirm_both(third["id"])
        await self.cog.try_ready(event_id, third["id"])
        self.assertEqual(self.cog.bracket.get(event_id, third["id"])["status"], "ready")
        with self.assertRaisesRegex(UserError, "dwa mecze"):
            await self.cog.start_match(1, event_id, third["id"])
        self.finalize(event_id, first["id"])
        await self.cog.after_result(event_id, first["id"])
        self.assertEqual({row["id"] for row in self.cog.bracket.active(event_id)}, {second["id"], third["id"]})
        self.cog.lobby.close.assert_awaited_once()
        self.assertEqual(self.cog.lobby.close.await_args.args[1]["id"], first["id"])

    async def test_admin_buttons_edit_the_tournament_and_refresh_public_details(self):
        event = self.create(4)
        event_id = event["id"]
        await self.cog.close_signup(1, event_id)
        before = self.cog.bracket.matches(event_id)
        first = before[0]
        self.cog.readiness.ensure_checkin(first, manual=True)
        self.confirm_both(first["id"])
        interaction = SimpleNamespace(guild_id=1, user=SimpleNamespace(id=99),
                                      permissions=SimpleNamespace(administrator=True),
                                      response=SimpleNamespace(send_modal=AsyncMock(), defer=AsyncMock()),
                                      edit_original_response=AsyncMock())
        view = TournamentAdminView(self.cog, interaction, event_id)
        self.addCleanup(view.stop)
        view.render()
        await view.settings.callback(interaction)
        form = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(form, EditTournament)
        form.name._value, form.description._value, form.start._value = "Puchar finałowy", "Zasady serwera.", "10m"
        interaction.permissions.administrator = False
        with self.assertRaises(UserError):
            await form.on_submit(interaction)
        interaction.permissions.administrator = True
        await form.on_submit(interaction)
        after = self.cog.bracket.matches(event_id)
        self.assertEqual([row["scheduled_at"] + 480 for row in before], [row["scheduled_at"] for row in after])
        self.assertEqual(self.cog.readiness.confirmed(first["id"]), (False, False))

        await view.format.callback(interaction)
        form = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(form, EditFormat)
        form.maps._value = "Mirage, Inferno, Ancient"
        form.rounds._value = "final=BO3"
        await form.on_submit(interaction)
        updated = self.cog.store.by_id(event_id)
        self.assertEqual(self.cog.bracket.matches(event_id)[-1]["best_of"], 3)
        self.assertEqual(self.cog.store.maps(1), ["Mirage"])
        info = self.cog.render_info(updated)
        self.assertIn("Puchar finałowy", info.title)
        self.assertIn("Zasady serwera.", info.description)
        self.assertIn("Finał **BO3**", next(field.value for field in info.fields if field.name == "Formaty rund"))

    async def test_maximum_bracket_and_administration_menu_fit_discord(self):
        event = self.create(32)
        event_id = event["id"]
        event = self.cog.finish_signup(event, automatic=False)
        bracket = self.cog.render_bracket(event)
        self.assertEqual(len(self.cog.bracket.matches(event_id)), 31)
        self.assertLessEqual(len(bracket), 6000)
        self.assertTrue(all(len(field.value) <= 1024 for field in bracket.fields))
        view = TournamentAdminView(self.cog, SimpleNamespace(guild_id=1, user=SimpleNamespace(id=99)), event_id)
        self.addCleanup(view.stop)
        view.render()
        self.assertFalse(view.start_match.disabled)
        self.assertEqual(sum(len(item.options) for item in view.children if hasattr(item, "options")), 31)

    async def test_player_can_inspect_all_team_rosters_and_current_captain(self):
        event = self.cog.store.create(1, 10, 99, "Puchar 2v2", 2, 1, self.now + 120, self.now + 90,
                                      32, 300, True)
        for captain in range(100, 132):
            self.cog.teams.create_team(event["id"], 1, captain, f"Ekipa {captain}")
        last = self.cog.teams.team_for(event["id"], 131)
        invitation, _, _ = self.cog.teams.create_invitation(event["id"], 1, 131, 200)
        self.cog.teams.decide(invitation["id"], 200, "accept")
        access = SimpleNamespace(view_channel=True)
        interaction = SimpleNamespace(guild_id=1, user=SimpleNamespace(id=88),
                                      guild=SimpleNamespace(get_channel=lambda _: SimpleNamespace(
                                          permissions_for=lambda member: access)),
                                      permissions=SimpleNamespace(administrator=False),
                                      response=SimpleNamespace(edit_message=AsyncMock()))
        with patch("commands.tournaments.reply", new_callable=AsyncMock) as send:
            await self.cog.show_panel(interaction, event["id"])
        view = send.await_args.kwargs["view"]
        menus = [item for item in view.children if hasattr(item, "options")]
        self.assertEqual([len(menu.options) for menu in menus], [20, 12])
        menus[1]._values = [str(last["id"])]
        await menus[1].callback(interaction)
        selected = interaction.response.edit_message.await_args.kwargs
        roster = str(selected["embed"].to_dict())
        self.assertIn("Ekipa 131", roster)
        self.assertIn("<@131>", roster)
        self.assertIn("<@200>", roster)
        self.assertNotIn("<@100>", roster)
        self.assertIn("Kapitan", roster)
        self.assertEqual(selected["allowed_mentions"].to_dict()["parse"], [])
        self.cog.teams.leave(event["id"], 1, 131)
        await menus[1].callback(interaction)
        roster = str(interaction.response.edit_message.await_args.kwargs["embed"].to_dict())
        self.assertNotIn("<@131>", roster)
        self.assertIn("<@200>", roster)
        access.view_channel = False
        with self.assertRaises(UserError):
            await menus[1].callback(interaction)
