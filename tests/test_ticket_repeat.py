import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from commands.ticket import NewTicketButton, NewTicketPicker, TicketPanel, Tickets
from commands.ticket_store import TicketStore, now_seconds
from utils.common import UserError
from utils.config import open_database


class TicketRepeatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = open_database(":memory:")
        self.store = TicketStore(self.db)
        self.store.save_category(10, "help", "Pomoc", 20, 30, 40, 1, ["Opisz sprawę"])
        self.store.save_panel(10, 60, 70)
        self.bot = SimpleNamespace(settings=lambda _: {"tickets_enabled": True}, db=self.db)
        self.cog = SimpleNamespace(service=SimpleNamespace(store=self.store))
        self.views = []

    async def asyncTearDown(self):
        for view in self.views:
            view.stop()
        self.db.close()

    def interaction(self, *, user=50, guild=10, message=70):
        return SimpleNamespace(guild_id=guild, user=SimpleNamespace(id=user), channel_id=60,
                               message=SimpleNamespace(id=message), client=self.bot,
                               response=SimpleNamespace(send_modal=AsyncMock()))

    async def fresh_picker(self, interaction=None):
        interaction = interaction or self.interaction()
        reply = AsyncMock()
        # Registry tests reload extensions. Patch the namespace belonging to the
        # imported callback instead of whichever module is now in sys.modules.
        with patch.dict(NewTicketButton.callback.__globals__, {"reply": reply}):
            await NewTicketButton(self.cog).callback(interaction)
        picker = reply.call_args.kwargs["view"]
        self.assertIsInstance(picker, NewTicketPicker)
        self.views.append(picker)
        return picker

    async def open_form(self, picker, interaction=None):
        interaction = interaction or self.interaction()
        select = picker.children[0]
        select._values = ["help"]
        await select.callback(interaction)
        return interaction.response.send_modal.call_args.args[0]

    async def test_public_panel_uses_repeatable_button_instead_of_sticky_dropdown(self):
        panel = TicketPanel(self.cog, self.store.categories(10))
        self.views.append(panel)
        self.assertTrue(panel.is_persistent())
        self.assertEqual([child.custom_id for child in panel.children], ["ticket:new"])
        self.assertFalse(any(isinstance(child, discord.ui.Select) for child in panel.children))
        legacy = TicketPanel(self.cog, [], legacy=True)
        self.views.append(legacy)
        self.assertIn("ticket:panel", [child.custom_id for child in legacy.children])

    async def test_same_category_can_be_opened_again_after_first_ticket_is_closed(self):
        first = await self.open_form(await self.fresh_picker())
        row = self.store.reserve(first.form_id, 10, 50, ["Pierwsza sprawa"], now_seconds())
        self.store.status(row["id"], "closed")
        second = await self.open_form(await self.fresh_picker())
        self.assertNotEqual(first.form_id, second.form_id)
        second_row = self.store.reserve(second.form_id, 10, 50, ["Druga sprawa"], now_seconds())
        self.assertNotEqual(row["id"], second_row["id"])
        self.assertEqual(second_row["number"], row["number"] + 1)

    async def test_repeat_button_does_not_bypass_category_quota_or_double_submit_guard(self):
        form = await self.open_form(await self.fresh_picker())
        first = self.store.reserve(form.form_id, 10, 50, ["Ta sama sprawa"], now_seconds())
        self.assertEqual(self.store.reserve(form.form_id, 10, 50, ["Ta sama sprawa"], now_seconds())["id"], first["id"])
        next_form = await self.open_form(await self.fresh_picker())
        with self.assertRaisesRegex(UserError, "limit"):
            self.store.reserve(next_form.form_id, 10, 50, ["Druga sprawa"], now_seconds())

    async def test_private_picker_rejects_foreign_owner_and_stale_source(self):
        picker = await self.fresh_picker()
        with self.assertRaisesRegex(UserError, "własne"):
            await self.open_form(picker, self.interaction(user=51))
        self.db.execute("DELETE FROM ticket_panels")
        self.db.commit()
        with self.assertRaisesRegex(UserError, "nieaktualny"):
            await self.open_form(picker)
        with self.assertRaisesRegex(UserError, "niedostępny"):
            await NewTicketButton(self.cog).callback(self.interaction())

    async def test_private_picker_is_single_use_but_new_button_opens_another(self):
        picker = await self.fresh_picker()
        first = await self.open_form(picker)
        with self.assertRaisesRegex(UserError, "wykorzystany"):
            await self.open_form(picker)
        again = await self.fresh_picker()
        self.assertIsNot(picker, again)
        # An unsubmitted form is safely reused, so opening more pickers cannot
        # create extra reservations or a stream of parallel tickets.
        second = await self.open_form(again)
        self.assertEqual(first.form_id, second.form_id)

    async def test_existing_recorded_public_panels_are_upgraded_without_new_message(self):
        legacy = TicketPanel(self.cog, [], legacy=True)
        self.views.append(legacy)
        message = SimpleNamespace(components=[discord.ActionRow(row) for row in legacy.to_components()],
                                  edit=AsyncMock())
        guild = SimpleNamespace(id=10)
        channel = SimpleNamespace(id=60, guild=guild, fetch_message=AsyncMock(return_value=message))
        cog = SimpleNamespace(bot=SimpleNamespace(db=self.db, get_guild=lambda _: guild,
                                                 get_channel=lambda _: channel), service=SimpleNamespace(store=self.store))
        await Tickets.refresh_entry_panels(cog)
        channel.fetch_message.assert_awaited_once_with(70)
        view = message.edit.call_args.kwargs["view"]
        self.views.append(view)
        self.assertEqual([item.custom_id for item in view.children], ["ticket:new"])
        message.components = [discord.ActionRow(row) for row in view.to_components()]
        await Tickets.refresh_entry_panels(cog)
        message.edit.assert_awaited_once()
