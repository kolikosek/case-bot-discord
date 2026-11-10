import unittest
from types import SimpleNamespace

from discord import app_commands

from commands.giveaway import panel_embed
from commands.ticket import TicketControls
from utils.style import SUCCESS, command_ref


class StyleTests(unittest.IsolatedAsyncioTestCase):
    async def test_help_uses_registered_subgroup_path(self):
        root = app_commands.Group(name="skrzynki", description="Skrzynki")
        battles = app_commands.Group(name="bitwy", description="Bitwy", parent=root)

        @battles.command(name="pokaz", description="Pokaż bitwę")
        async def show(interaction):
            pass

        bot = SimpleNamespace(tree=SimpleNamespace(get_command=lambda name: root if name == "skrzynki" else None))
        self.assertEqual(command_ref(bot, "skrzynki", "pokaz"), "`/skrzynki bitwy pokaz`")

    async def test_public_cards_keep_recovery_marker_and_button_ids(self):
        contest = {
            "id": 7, "status": "active", "prize": "Test", "description": "", "winners": 1,
            "organizer_id": 42, "starts_at": 10, "ends_at": 99, "required": "[]", "excluded": "[]",
            "account_days": 0, "member_days": 0,
        }
        embed = panel_embed(contest, 2, None, None, now=20)
        self.assertEqual(embed.footer.text, "Giveaway #7")
        self.assertEqual(embed.colour.value, SUCCESS)
        self.assertIn("Zgłoszenia otwarte", embed.description)
        buttons = {button.custom_id: button for button in TicketControls(None, "all").children}
        self.assertIn("ticket:close", buttons)
        self.assertIn("ticket:reopen", buttons)
        self.assertTrue(all(button.emoji for button in buttons.values()))
