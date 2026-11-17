import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from commands.temp_voice import TempVoice, settings_embed
from commands.temp_voice_ui import DeleteRoomView, RoomModal, RoomPanel, RoomUserView, room_embed
from utils.common import UserError
from utils.config import open_database


class Response:
    def __init__(self):
        self.done = False
        self.type = None
        self.send_message = AsyncMock()
        self.edit_message = AsyncMock()
        self.send_modal = AsyncMock()

    def is_done(self):
        return self.done

    async def defer(self, **kwargs):
        self.done = True
        self.type = discord.InteractionResponseType.deferred_channel_message


async def empty_history(**kwargs):
    if False:
        yield None


class TempVoiceUiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.owner = SimpleNamespace(id=20, bot=False)
        self.guild = SimpleNamespace(id=1)
        self.channel = MagicMock(spec=discord.VoiceChannel)
        self.channel.id = 200
        self.channel.guild = self.guild
        self.channel.name = "Pokój gracza"
        self.channel.members = [self.owner]
        self.channel.history = empty_history
        self.message = SimpleNamespace(id=700, channel=self.channel, edit=AsyncMock())
        self.channel.send = AsyncMock(return_value=self.message)
        self.channel.fetch_message = AsyncMock(return_value=self.message)
        self.category = SimpleNamespace(id=900)
        self.hub = SimpleNamespace(id=100, category=self.category)
        self.channels = {100: self.hub, 200: self.channel, 900: self.category}
        self.guild.get_channel = self.channels.get
        self.bot = SimpleNamespace(db=self.db, user=SimpleNamespace(id=999))
        self.cog = TempVoice(self.bot)
        self.addAsyncCleanup(self.cog.cog_unload)
        store = self.cog.service.store
        room = store.reserve(1, 20, 900, "Gracz", [], limit=6)
        store.activate(room["id"], 200)
        store.set_panel(200, 700)
        self.room = store.room(200)

    def interaction(self, actor=20, *, administrator=False, message_id=700):
        return SimpleNamespace(guild_id=1, guild=self.guild, channel_id=200, channel=self.channel,
                               user=SimpleNamespace(id=actor), permissions=SimpleNamespace(administrator=administrator),
                               message=SimpleNamespace(id=message_id) if message_id is not None else None,
                               response=Response(), edit_original_response=AsyncMock(),
                               followup=SimpleNamespace(send=AsyncMock()), client=self.bot)

    def assert_embed_limits(self, embed):
        self.assertLessEqual(len(embed), 6000)
        self.assertLessEqual(len(embed.title or ""), 256)
        self.assertLessEqual(len(embed.description or ""), 4096)
        self.assertLessEqual(len(embed.fields), 25)
        for field in embed.fields:
            self.assertLessEqual(len(field.value), 1024)
            self.assertLessEqual(len(field.name), 256)

    async def test_persistent_panel_has_explicit_security_actions_within_component_limits(self):
        room = {**self.room, "locked": True, "hidden": True}
        panel = RoomPanel(self.cog, room)
        self.addCleanup(panel.stop)
        self.assertTrue(panel.is_persistent())
        self.assertEqual(len(panel.children), 14)
        self.assertEqual(len({item.custom_id for item in panel.children}), 14)
        self.assertLessEqual(len(panel.to_components()), 5)
        self.assertTrue(panel.lock.disabled)
        self.assertTrue(panel.hide.disabled)
        self.assertFalse(panel.unlock.disabled)
        self.assertFalse(panel.show.disabled)
        self.assert_embed_limits(room_embed(self.channel, room))
        self.assert_embed_limits(settings_embed(None))

    async def test_owner_and_admin_only_and_stale_public_panel_rejected(self):
        panel = self.cog.persistent
        with self.assertRaisesRegex(UserError, "właściciel"):
            await panel.interaction_check(self.interaction(30))
        self.assertTrue(await panel.interaction_check(self.interaction()))
        self.assertTrue(await panel.interaction_check(self.interaction(30, administrator=True)))
        with self.assertRaisesRegex(UserError, "nieaktualny"):
            await panel.interaction_check(self.interaction(message_id=701))
        self.cog.service.store.update(self.room["id"], access={"40": "allow", "41": "block"})
        owner = self.interaction()
        await panel.access.callback(owner)
        message = owner.response.send_message.call_args.kwargs
        self.assertTrue(message["ephemeral"])
        self.assertEqual([field.value for field in message["embed"].fields], ["<@40>", "<@41>"])
        with self.assertRaisesRegex(UserError, "właściciel"):
            await panel.access.callback(self.interaction(30))

    async def test_publication_sends_to_voice_chat_and_records_message(self):
        self.cog.service.store.update(self.room["id"], panel_id=None)
        message = await self.cog.publish_panel(self.channel, self.room)
        self.assertIs(message, self.message)
        self.channel.send.assert_awaited_once()
        kwargs = self.channel.send.call_args.kwargs
        self.assertIn("tempvoice:200", kwargs["embed"].footer.text)
        self.assertTrue(kwargs["view"].is_persistent())
        self.addCleanup(kwargs["view"].stop)
        self.assertFalse(kwargs["allowed_mentions"].users)
        self.assertEqual(self.cog.service.store.room(200)["panel_id"], 700)

    async def test_restart_publication_updates_existing_message(self):
        await self.cog.publish_panel(self.channel, self.room)
        self.channel.fetch_message.assert_awaited_once_with(700)
        self.message.edit.assert_awaited_once()
        self.channel.send.assert_not_awaited()
        self.addCleanup(self.message.edit.call_args.kwargs["view"].stop)

    async def test_missing_saved_message_reuses_marker_after_crash(self):
        self.channel.fetch_message.side_effect = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "gone")
        orphan = SimpleNamespace(id=701, author=self.bot.user, embeds=[room_embed(self.channel, self.room)], edit=AsyncMock())

        async def history(**kwargs):
            yield orphan

        self.channel.history = history
        await self.cog.publish_panel(self.channel, self.room)
        orphan.edit.assert_awaited_once()
        self.channel.send.assert_not_awaited()
        self.addCleanup(orphan.edit.call_args.kwargs["view"].stop)
        self.assertEqual(self.cog.service.store.room(200)["panel_id"], 701)

    async def test_stale_lock_button_never_turns_locked_room_back_open(self):
        self.cog.service.store.update(self.room["id"], locked=True)
        self.cog.service.action = AsyncMock()
        await self.cog.persistent.lock.callback(self.interaction())
        self.assertEqual(self.cog.service.action.call_args.args[1:3], ("set_lock", True))
        await self.cog.persistent.hide.callback(self.interaction())
        self.assertEqual(self.cog.service.action.call_args.args[1:3], ("set_hidden", True))

    async def test_modal_rechecks_ownership_and_original_panel_on_submission(self):
        modal = RoomModal(self.cog, self.room, 20, "rename")
        self.addCleanup(modal.stop)
        modal.value._value = "Nowy pokój"
        self.cog.service.action = AsyncMock()
        self.cog.service.store.update(self.room["id"], owner_id=30)
        with self.assertRaisesRegex(UserError, "właściciel"):
            await modal.on_submit(self.interaction(message_id=None))
        self.cog.service.action.assert_not_awaited()
        self.cog.service.store.update(self.room["id"], owner_id=20, panel_id=701)
        with self.assertRaisesRegex(UserError, "nieaktualny"):
            await modal.on_submit(self.interaction(message_id=None))

    async def test_limit_modal_validates_input_and_passes_original_panel_refs(self):
        self.cog.service.action = AsyncMock()
        modal = RoomModal(self.cog, self.room, 20, "limit")
        self.addCleanup(modal.stop)
        for invalid in ("-1", "100", "x", "９"):
            modal.value._value = invalid
            with self.subTest(value=invalid), self.assertRaises(UserError):
                await modal.on_submit(self.interaction(message_id=None))
        modal.value._value = "0"
        await modal.on_submit(self.interaction(message_id=None))
        self.assertEqual(self.cog.service.action.call_args.args[1:3], ("limit", 0))
        self.assertEqual(self.cog.service.action.call_args.kwargs, {"channel_id": 200, "panel_id": 700})

    async def test_auxiliary_user_select_uses_original_panel_not_private_message_id(self):
        self.cog.service.action = AsyncMock()
        view = RoomUserView(self.cog, self.room, 20, "allow")
        self.addCleanup(view.stop)
        interaction = self.interaction(message_id=850)
        select = view.children[0]
        member = SimpleNamespace(id=30)
        select._values = [member]
        self.assertTrue(await view.interaction_check(interaction))
        await select.callback(interaction)
        self.assertEqual(self.cog.service.action.call_args.args[1:3], ("allow", member))
        self.assertEqual(self.cog.service.action.call_args.kwargs["panel_id"], 700)
        self.assertTrue(view.is_finished())

    async def test_delete_requires_confirmation_and_cancel_cannot_race_confirm(self):
        self.cog.service.action = AsyncMock()
        view = DeleteRoomView(self.cog, self.room, 20)
        self.addCleanup(view.stop)
        interaction = self.interaction(message_id=850)
        entered, release = asyncio.Event(), asyncio.Event()

        async def pause_edit(**kwargs):
            entered.set()
            await release.wait()

        interaction.response.edit_message.side_effect = pause_edit
        task = asyncio.create_task(view.confirm.callback(interaction))
        try:
            await entered.wait()
            with self.assertRaisesRegex(UserError, "wykorzystane"):
                await view.cancel.callback(self.interaction(message_id=850))
            self.cog.service.action.assert_not_awaited()
        finally:
            release.set()
            await task
        self.assertEqual(self.cog.service.action.call_args.args[1], "delete")
        self.assertTrue(view.is_finished())

    async def test_config_status_and_admin_check(self):
        self.cog.service.configure = AsyncMock()
        interaction = self.interaction(administrator=True)
        await TempVoice.configure.callback(self.cog, interaction)
        self.cog.service.configure.assert_not_awaited()
        self.assertIn("Wyłączone", str(interaction.edit_original_response.call_args.kwargs["embed"].to_dict()))
        with self.assertRaisesRegex(UserError, "administrator"):
            await TempVoice.configure.callback(self.cog, self.interaction())

    async def test_config_preserves_existing_defaults_and_selects_new_hub_category(self):
        self.cog.service.store.configure(1, 100, 900, True, 6, True)
        self.cog.service.configure = AsyncMock(return_value=self.cog.service.store.settings(1))
        await TempVoice.configure.callback(self.cog, self.interaction(administrator=True), limit=8)
        kwargs = self.cog.service.configure.call_args.kwargs
        self.assertEqual(kwargs, {"category": self.category, "enabled": True, "limit": 8, "private": True})
        alternative = SimpleNamespace(id=901)
        hub = SimpleNamespace(id=101, category=alternative)
        await TempVoice.configure.callback(self.cog, self.interaction(administrator=True), kanal=hub)
        self.assertIs(self.cog.service.configure.call_args.args[1], hub)
        self.assertIs(self.cog.service.configure.call_args.kwargs["category"], alternative)

    async def test_config_disable_works_when_previous_hub_is_missing(self):
        self.cog.service.store.configure(1, 101, None, True, 6, True)
        await TempVoice.configure.callback(self.cog, self.interaction(administrator=True), wlaczone=False)
        settings = self.cog.service.store.settings(1)
        self.assertFalse(settings["enabled"])
        self.assertEqual(settings["user_limit"], 6)
        self.assertTrue(settings["private"])
