import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
import random
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

import discord

from commands.giveaway import (
    DAY, PARTICIPANTS_PER_PAGE, RETRY, GiveawayButton, GiveawayForm, GiveawayService, Giveaways, Terms,
    panel_view, parse_date,
)
from utils.common import UserError


class GiveawayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "giveaways.sqlite3"
        self.now = 1_800_000_000
        self.members = {}
        self.resolved = []
        self.published = []
        self.notified = []
        self.fail_publish = False
        self.db = None
        self.addCleanup(lambda: self.db.close())
        self.open()

    def open(self):
        if self.db is not None:
            self.db.close()
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.service = GiveawayService(
            self.db, resolve_member=self.member, publish=self.publish, notify=self.notify,
            clock=lambda: self.now, rng=random.Random(7),
        )

    def allow(self, user_id, *roles):
        self.members[user_id] = SimpleNamespace(
            bot=False, roles=[SimpleNamespace(id=role) for role in roles],
            created_at=datetime.fromtimestamp(self.now - 5 * DAY, UTC),
            joined_at=datetime.fromtimestamp(self.now - 3 * DAY, UTC),
        )

    async def member(self, guild_id, user_id):
        self.resolved.append((guild_id, user_id))
        return self.members.get(user_id)

    async def publish(self, row, entrants, original, reroll):
        if self.fail_publish:
            raise OSError("Nie udało się zapisać wiadomości")
        self.published.append((row["status"], entrants, original, reroll))
        return 1101

    async def notify(self, row, user_id):
        self.notified.append(user_id)
        raise OSError("DM niedostępne")

    async def contest(self, *, winners=1, required=(), excluded=(), scheduled=False):
        row = self.service.create(1, 20, 10, Terms(
            "Nagroda", "Opis", winners, self.now + (10 if scheduled else 0), self.now + 60,
            required, excluded, 2, 2,
        ))
        await self.service.refresh(1, row["id"])
        return row["id"]

    async def test_restart_draw_and_publish_retry_preserve_winner(self):
        self.allow(20)
        contest_id = await self.contest()
        await self.service.entry(1, contest_id, 20, 1101, True)
        self.now += 61
        self.open()
        self.fail_publish = True
        await self.service.tick()
        contest = self.service.find(1, contest_id)
        self.assertEqual((contest["status"], contest["dirty"]), ("ended", 1))
        self.assertEqual(self.db.execute("SELECT winners FROM gw_draws").fetchone()[0], "[20]")
        self.assertEqual(self.notified, [])

        self.open()
        self.resolved.clear()
        self.fail_publish = False
        self.now += RETRY
        await self.service.tick()
        self.assertEqual(self.resolved, [])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM gw_draws").fetchone()[0], 1)
        self.assertEqual(self.published[-1][0], "ended")
        self.assertEqual(json.loads(self.published[-1][2]["winners"]), [20])
        self.assertEqual(self.notified, [20])
        self.assertEqual(self.db.execute("SELECT state FROM gw_notifications").fetchone()[0], "failed")

    async def test_manual_and_automatic_draw_are_serialized(self):
        self.allow(20)
        contest_id = await self.contest()
        await self.service.entry(1, contest_id, 20, 1101, True)
        self.now += 61
        began, release = asyncio.Event(), asyncio.Event()

        async def blocked_member(guild_id, user_id):
            began.set()
            await release.wait()
            return await self.member(guild_id, user_id)

        self.service.resolve_member = blocked_member
        manual = asyncio.create_task(self.service.draw(1, contest_id, actor_id=10))
        await began.wait()
        automatic = asyncio.create_task(self.service.draw(1, contest_id))
        release.set()
        original, duplicate = await asyncio.gather(manual, automatic)
        self.assertEqual(json.loads(original["winners"]), [20])
        self.assertIsNone(duplicate)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM gw_draws").fetchone()[0], 1)

    async def test_join_checks_panel_roles_duplicates_and_current_time(self):
        contest_id = await self.contest(required=(1,), excluded=(2,), scheduled=True)
        self.allow(20, 1)
        with self.assertRaisesRegex(UserError, "poza okresem"):
            await self.service.entry(1, contest_id, 20, 1101, True)
        self.now += 11
        await self.service.tick()
        with self.assertRaisesRegex(UserError, "aktualną wiadomość"):
            await self.service.entry(1, contest_id, 20, 1100, True)
        self.allow(21, 1, 2)
        with self.assertRaisesRegex(UserError, "wykluczające"):
            await self.service.entry(1, contest_id, 21, 1101, True)
        await self.service.entry(1, contest_id, 20, 1101, True)
        with self.assertRaisesRegex(UserError, "już zgłoszenie"):
            await self.service.entry(1, contest_id, 20, 1101, True)
        await self.service.entry(1, contest_id, 20, 1101, False)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM gw_entries").fetchone()[0], 0)

    async def test_reroll_omits_previous_winners_and_checks_updated_roles(self):
        contest_id = await self.contest(winners=2, required=(1,))
        for user_id in (20, 21, 22):
            self.allow(user_id, 1)
            await self.service.entry(1, contest_id, user_id, 1101, True)
        self.allow(20)
        original = await self.service.draw(1, contest_id, actor_id=10)
        self.assertEqual(set(json.loads(original["winners"])), {21, 22})
        self.allow(20, 1)
        reroll = await self.service.draw(1, contest_id, actor_id=10, reroll=True)
        self.assertEqual(json.loads(reroll["winners"]), [20])

    async def test_deleted_panel_is_republished_and_open_panels_rechecked_after_restart(self):
        contest_id = await self.contest()
        await self.service.missing_panels(2, [1101])
        self.assertEqual(self.service.find(1, contest_id)["dirty"], 0)
        await self.service.missing_panels(1, [1101])
        self.assertEqual(self.service.find(1, contest_id)["dirty"], 1)
        await self.service.tick()
        self.assertEqual(self.service.find(1, contest_id)["dirty"], 0)

        self.open()
        self.service.refresh_open_panels()
        self.assertEqual(self.service.find(1, contest_id)["dirty"], 1)
        await self.service.tick()
        self.assertEqual(len(self.published), 3)

    async def test_restart_edits_original_panel_to_add_participants_button(self):
        contest_id = await self.contest()
        self.allow(20)
        await self.service.entry(1, contest_id, 20, 1101, True)
        await self.service.tick()
        self.open()

        message = SimpleNamespace(id=1101, author=SimpleNamespace(id=99), edit=AsyncMock())
        channel = Mock(spec=discord.TextChannel)
        channel.guild = SimpleNamespace(id=1)
        channel.fetch_message = AsyncMock(return_value=message)
        channel.send = AsyncMock()
        bot = SimpleNamespace(
            db=self.db, get_channel=lambda channel_id: channel, user=SimpleNamespace(id=99),
            wait_until_ready=AsyncMock(),
        )
        cog = Giveaways(bot)
        cog.service.clock = lambda: self.now
        await cog.wait_for_discord()
        await cog.service.tick()

        message.edit.assert_awaited_once()
        channel.send.assert_not_awaited()
        view = message.edit.call_args.kwargs["view"]
        self.assertIn(f"gw:participants:{contest_id}", {button.item.custom_id for button in view.children})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM gw_entries").fetchone()[0], 1)

    async def test_participants_response_is_private_and_reads_current_entries_on_each_page(self):
        contest_id = await self.contest()
        first_user = 20
        last_user = first_user + PARTICIPANTS_PER_PAGE
        for user_id in range(first_user, last_user + 1):
            self.allow(user_id)
            await self.service.entry(1, contest_id, user_id, 1101, True)
        self.open()
        response = SimpleNamespace(is_done=lambda: False, send_message=AsyncMock(), edit_message=AsyncMock())
        interaction = SimpleNamespace(
            client=SimpleNamespace(
                settings=lambda guild_id: {"giveaways_enabled": True},
                get_cog=lambda name: SimpleNamespace(service=self.service),
            ),
            guild_id=1, channel_id=20, message=SimpleNamespace(id=1101), user=SimpleNamespace(id=30),
            guild=SimpleNamespace(get_member=lambda user_id: SimpleNamespace(display_name="**Tester**")
                                  if user_id == first_user else None),
            permissions=SimpleNamespace(view_channel=True), response=response,
        )
        await GiveawayButton("participants", contest_id).callback(interaction)
        sent = response.send_message.call_args.kwargs
        self.assertTrue(sent["ephemeral"])
        self.assertFalse(sent["allowed_mentions"].users)
        self.assertIn(r"\*\*Tester\*\*", sent["embed"].description)
        self.assertNotIn(f"<@{last_user}>", sent["embed"].description)
        view = sent["view"]
        await view.update(interaction, 2)
        self.assertIn(f"<@{last_user}>", response.edit_message.call_args.kwargs["embed"].description)

        await self.service.entry(1, contest_id, last_user, 1101, False)
        refreshed = view.render(interaction, 2)
        self.assertIn("Strona 1/1", refreshed.footer.text)
        self.assertNotIn(f"<@{last_user}>", refreshed.description)
        self.assertTrue(view.next.disabled)

        with self.db:
            self.db.execute("UPDATE gw_contests SET message_id=1102 WHERE id=?", (contest_id,))
        with self.assertRaisesRegex(UserError, "aktualną wiadomość"):
            view.render(interaction, 1)

    async def test_persistent_panel_and_modal_serialization(self):
        contest_id = await self.contest(scheduled=True)
        row = self.service.find(1, contest_id)
        view = panel_view(row, self.now)
        self.assertTrue(view.is_persistent())
        self.assertTrue(all(button.item.disabled for button in view.children))
        self.assertEqual([button.item.custom_id for button in view.children], [
            f"gw:join:{contest_id}", f"gw:leave:{contest_id}", f"gw:participants:{contest_id}",
        ])
        form = GiveawayForm(None, 20, (), (), 0, 0)
        self.assertEqual([component["type"] for component in form.to_dict()["components"]], [18] * 5)
        self.assertEqual(
            {command.name for command in Giveaways.giveaway.commands},
            {"create", "form", "edit", "end", "reroll", "cancel", "list", "history"},
        )
        self.assertEqual(parse_date("15m", self.now), self.now + 900)
        with self.assertRaises(UserError):
            parse_date("2026-02-30T20:00:00+01:00", self.now)
        with self.assertRaises(UserError):
            parse_date("2026-02-28T20:00:00", self.now)
