import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord import app_commands

from commands.suggestions import SuggestionVote, Suggestions, ballot
from utils.common import UserError


class SuggestionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(db.close)
        self.channel = Mock(spec=discord.TextChannel, id=2, mention="<#2>")
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.message = SimpleNamespace(id=3, channel=self.channel, author=SimpleNamespace(id=4), edit=AsyncMock(),
                                       jump_url="https://discord.com/channels/1/2/3")
        self.channel.send = AsyncMock(return_value=self.message)
        self.bot = SimpleNamespace(db=db, user=self.message.author, add_dynamic_items=Mock(),
                                   remove_dynamic_items=Mock(), get_partial_messageable=Mock(return_value=self.channel))
        self.channel.get_partial_message = Mock(return_value=self.message)
        self.cog = Suggestions(self.bot)
        self.guild = SimpleNamespace(id=1, me=self.bot.user, get_channel=Mock(return_value=self.channel))
        self.interaction = SimpleNamespace(guild=self.guild, guild_id=1, channel_id=2,
                                           user=SimpleNamespace(id=5, bot=False),
                                           permissions=SimpleNamespace(administrator=True), message=self.message)

    async def publish(self):
        with patch("commands.suggestions.defer", new_callable=AsyncMock), patch("commands.suggestions.reply", new_callable=AsyncMock):
            await self.cog.configure.callback(self.cog, self.interaction, self.channel)
            await self.cog.add.callback(self.cog, self.interaction, "Wspólna gra", "Zbierzmy ekipę na piątek.")
        return self.cog.find(1, 1)

    async def test_votes_switch_survive_new_cog_and_can_be_withdrawn(self):
        row = await self.publish()
        self.assertEqual(row["message_id"], self.message.id)
        view = self.channel.send.call_args.kwargs["view"]
        self.assertEqual([item.custom_id for item in view.children], ["pomysl:up:1", "pomysl:down:1"])
        recreated = Suggestions(self.bot)
        await recreated.cog_load()
        self.bot.add_dynamic_items.assert_called_once_with(SuggestionVote)
        with patch("commands.suggestions.defer", new_callable=AsyncMock), patch("commands.suggestions.reply", new_callable=AsyncMock):
            await self.cog.vote(self.interaction, 1, "up")
            await recreated.vote(self.interaction, 1, "down")
            self.assertEqual(self.message.edit.call_args.kwargs["embed"].fields[2].value, "👍 **0** · 👎 **1**")
            await recreated.vote(self.interaction, 1, "down")
            self.assertEqual(self.message.edit.call_args.kwargs["embed"].fields[2].value, "👍 **0** · 👎 **0**")

    async def test_only_admin_can_finish_and_finished_card_cannot_be_voted_on(self):
        await self.publish()
        state = app_commands.Choice(name="Wdrożone", value="implemented")
        with patch("commands.suggestions.defer", new_callable=AsyncMock), patch("commands.suggestions.reply", new_callable=AsyncMock):
            self.interaction.permissions.administrator = False
            with self.assertRaisesRegex(UserError, "administrator"):
                await self.cog.status.callback(self.cog, self.interaction, 1, state, "Przyjęto")
            self.interaction.permissions.administrator = True
            await self.cog.status.callback(self.cog, self.interaction, 1, state, "Gotowe na serwerze")
            self.assertIsNone(ballot(self.cog.find(1, 1)))
            self.assertEqual(self.message.edit.call_args.kwargs["embed"].fields[3].value, "Gotowe na serwerze")
            with self.assertRaisesRegex(UserError, "zakończone"):
                await self.cog.vote(self.interaction, 1, "up")

    async def test_vote_rejects_a_different_message(self):
        await self.publish()
        self.interaction.message = SimpleNamespace(id=6)
        with patch("commands.suggestions.defer", new_callable=AsyncMock):
            with self.assertRaisesRegex(UserError, "oryginalną"):
                await self.cog.vote(self.interaction, 1, "up")

    async def test_hidden_board_cannot_receive_suggestions_from_member(self):
        await self.publish()
        self.channel.send.reset_mock()
        self.channel.permissions_for.return_value = discord.Permissions.none()
        with self.assertRaisesRegex(UserError, "dostępu do kanału"):
            await self.cog.add.callback(self.cog, self.interaction, "Ukryty", "Nie widzę kanału.")
        self.channel.send.assert_not_awaited()
