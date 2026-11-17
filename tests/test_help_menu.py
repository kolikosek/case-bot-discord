from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import discord
from discord import app_commands

from commands.help_menu import HelpView, available_commands
from utils.common import UserError


async def sample(interaction: discord.Interaction, link: str, liczba: int = 1):
    pass


def fixture(*, administrator=False, organizer=False):
    roots = []
    for name, leaves in (("music", ["link"] + [f"test{n}" for n in range(27)]),
                         ("giveaway", ["list", "history", "create"]),
                         ("config", ["show"]), ("skrzynki", ["lista"])):
        group = app_commands.Group(name=name, description=name)
        nested = app_commands.Group(name="dodatki", description="Więcej komend") if name == "music" else None
        if nested:
            group.add_command(nested)
        for index, leaf in enumerate(leaves):
            target = nested if nested is not None and index >= 20 else group
            target.add_command(app_commands.Command(name=leaf, description="Opis komendy", callback=sample))
        roots.append(group)
    bot = SimpleNamespace(tree=SimpleNamespace(walk_commands=lambda: (cmd for group in roots for cmd in group.walk_commands())),
                          settings=lambda _: {"giveaways_enabled": True, "cases_enabled": False, "giveaway_role_id": 50},
                          get_cog=lambda _: None)
    interaction = SimpleNamespace(guild_id=1, user=SimpleNamespace(id=2, roles=[SimpleNamespace(id=50)] if organizer else []),
                                  permissions=SimpleNamespace(administrator=administrator), client=SimpleNamespace(),
                                  response=SimpleNamespace(edit_message=AsyncMock()))
    return bot, interaction


class HelpMenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_menu_respects_modules_admin_and_giveaway_organizer(self):
        bot, interaction = fixture()
        visible = available_commands(bot, interaction)
        self.assertNotIn("skrzynki", visible)
        self.assertNotIn("config", visible)
        self.assertEqual([cmd.name for cmd in visible["giveaway"]], ["history", "list"])
        interaction.user.roles = [SimpleNamespace(id=50)]
        self.assertIn("create", [cmd.name for cmd in available_commands(bot, interaction)["giveaway"]])
        interaction.permissions.administrator = True
        self.assertIn("config", available_commands(bot, interaction))

    async def test_select_command_details_pagination_and_owner_guard(self):
        bot, interaction = fixture()
        view = HelpView(bot, interaction)
        self.addCleanup(view.stop)
        category = view.children[0]
        category._values = ["music"]
        self.assertTrue(await view.interaction_check(interaction))
        await category.callback(interaction)
        self.assertEqual(view.root, "music")
        self.assertEqual(len(view.children[1].options), 25)
        command = view.children[1]
        command._values = ["music link"]
        await command.callback(interaction)
        embed = view.embed()
        self.assertIn("/music link", embed.title)
        self.assertIn("<link>", embed.fields[0].value)
        self.assertIn("[liczba]", embed.fields[0].value)
        self.assertLess(len(embed), 6000)
        self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))
        await view.children[-1].callback(interaction)
        self.assertEqual(view.page, 1)
        self.assertEqual(len(view.children[1].options), 3)
        interaction.user.id = 99
        with self.assertRaises(UserError):
            await view.interaction_check(interaction)
        interaction.response.edit_message.assert_awaited()

    async def test_search_filters_visible_commands_and_can_be_cleared(self):
        bot, interaction = fixture()
        view = HelpView(bot, interaction)
        self.addCleanup(view.stop)
        await view.apply_search(interaction, "MUZYKA /link")
        self.assertEqual(list(view.commands), ["music"])
        self.assertEqual([command.name for command in view.commands["music"]], ["link"])
        await view.apply_search(interaction, "/config show")
        self.assertFalse(view.commands)
        self.assertIn("Brak wyników", view.embed().description)
        await view.apply_search(interaction, "")
        self.assertIn("giveaway", view.commands)
