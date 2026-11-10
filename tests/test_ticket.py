import asyncio
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from commands.ticket import TicketControls, TicketForm, TicketPanel
from commands.ticket_service import TicketService, can_close, check_private_logs, transcript_parts
from commands.ticket_store import TicketStore, now_seconds
from utils.common import UserError


def open_database(path=":memory:"):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def configure(store, key="pomoc", limit=1):
    store.save_category(10, key, "Pomoc", 20, 30, 40, limit, ["Co się stało?"])
    return store.category(10, key)


def reserve(store, category, now, author_id=50):
    form = store.form_for(10, author_id, category, now)
    return store.reserve(form["id"], 10, author_id, ["Szczegóły"], now)


def fake_member(member_id, support=False):
    return SimpleNamespace(
        id=member_id, display_name=f"Osoba {member_id}", bot=False,
        guild_permissions=discord.Permissions.none(),
        get_role=lambda role_id: support and role_id == 20,
    )


def history_message(content, author, timestamp, message_id=80):
    return SimpleNamespace(id=message_id, content=content, author=author, attachments=[], webhook_id=None,
                           created_at=datetime.fromtimestamp(timestamp, UTC))


class FakeChannel:
    type = discord.ChannelType.text

    def __init__(self, channel_id, guild=None, messages=()):
        self.id = channel_id
        self.guild = guild
        self.messages = list(messages)
        self.edit = AsyncMock()
        self.send = AsyncMock(side_effect=self.post)
        self.delete = AsyncMock()
        self.public = False
        self.overwrites = {}

    async def history(self, **kwargs):
        for message in self.messages:
            yield message

    async def post(self, content, **kwargs):
        message = history_message(content, self.guild.me, now_seconds(), message_id=100 + len(self.messages))
        self.messages.append(message)
        return message

    def permissions_for(self, who):
        if who == self.guild.default_role:
            return discord.Permissions(view_channel=self.public)
        return discord.Permissions.all()


class FakeGuild:
    def __init__(self):
        self.id = 10
        self.me = discord.Object(id=90, type=discord.Member)
        self.default_role = discord.Object(id=10, type=discord.Role)
        self.role = discord.Object(id=20, type=discord.Role)
        self.channels = {30: SimpleNamespace(id=30, type=discord.ChannelType.category,
                                             permissions_for=lambda _: discord.Permissions.all())}
        self.creations = 0
        self.members = {}

    async def fetch_channel(self, channel_id):
        return self.channels.get(channel_id)

    async def fetch_channels(self):
        return list(self.channels.values())

    def get_role(self, role_id):
        return self.role if role_id == 20 else None

    def get_member(self, member_id):
        return self.members.get(member_id)

    async def create_text_channel(self, name, *, category, topic, overwrites, **kwargs):
        self.creations += 1
        channel = FakeChannel(70, self)
        channel.topic, channel.category_id, channel.overwrites = topic, category.id, overwrites
        self.channels[channel.id] = channel
        await asyncio.sleep(0)
        return channel


def service_for(db, message_content=True):
    bot = SimpleNamespace(db=db, intents=discord.Intents(message_content=message_content),
                          settings=lambda guild_id: {"tickets_enabled": True})
    service = TicketService(bot, lambda ticket, category: None)
    service.refresh = AsyncMock()
    return service


class TicketStoreTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database()
        self.addCleanup(self.db.close)
        self.store = TicketStore(self.db)
        self.category = configure(self.store)
        self.now = now_seconds()

    def test_same_form_recovers_reservation_and_limit_prevents_duplicate(self):
        form = self.store.form_for(10, 50, self.category, self.now)
        self.assertEqual(form["id"], self.store.form_for(10, 50, self.category, self.now)["id"])
        first = self.store.reserve(form["id"], 10, 50, ["Pierwsza"], self.now)
        repeat = self.store.reserve(form["id"], 10, 50, ["Druga"], self.now)
        self.assertEqual(first["id"], repeat["id"])
        self.assertIn("Pierwsza", repeat["answers"])
        with self.assertRaisesRegex(UserError, "limit"):
            reserve(self.store, self.category, self.now)

    def test_move_reserves_destination_before_discord_updates_channel(self):
        other = configure(self.store, "inne")
        original = reserve(self.store, self.category, self.now)
        self.store.status(original["id"], "open")
        moving = self.store.begin_mutation(self.store.get(original["id"]), "category-change", "inne")
        with self.assertRaisesRegex(UserError, "limit"):
            reserve(self.store, other, self.now)
        self.store.end_mutation(moving, self.now)
        self.assertEqual(self.store.get(original["id"])["cat_key"], "inne")
        self.assertEqual(self.store.get(original["id"])["pending_action"], None)

    def test_transcript_escapes_content_and_checks_links(self):
        author = SimpleNamespace(id=13, display_name="<img src=x onerror=alert(1)>")
        message = history_message("<script>alert(1)</script>", author, self.now)
        message.attachments = [
            SimpleNamespace(filename="&script", url="javascript:alert(1)"),
            SimpleNamespace(filename="<plik>", url="https://cdn.discordapp.com/x?q=1&n=2"),
        ]
        document = transcript_parts([message], 1, "<pomoc>", "<powód>")[0].decode()
        self.assertNotIn("<script>", document)
        self.assertNotIn("javascript:", document)
        self.assertIn("&lt;script&gt;", document)
        self.assertIn("q=1&amp;n=2", document)
        self.assertIn("&lt;powód&gt;", document)

    def test_persistent_views_and_form_components(self):
        form = self.store.form_for(10, 50, self.category, self.now)
        self.assertTrue(TicketPanel(None, [self.category]).is_persistent())
        self.assertTrue(TicketControls(None, "all").is_persistent())
        payload = TicketForm(None, form, self.category).to_components()
        self.assertEqual(payload[0]["type"], 18)
        self.assertEqual(payload[0]["component"]["type"], 4)


class TicketServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_creation_forbidden_releases_slot_and_recovers_legacy_reservation(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                db = open_database()
                self.addCleanup(db.close)
                service = service_for(db)
                category = configure(service.store)
                guild = FakeGuild()
                row = reserve(service.store, category, now_seconds())
                original_create = guild.create_text_channel
                denied = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"),
                                            {"code": 50013, "message": "Missing Permissions"})
                guild.create_text_channel = AsyncMock(side_effect=denied)
                with self.assertLogs("discordbot.ticket", level="WARNING"):
                    if legacy:
                        self.assertIsNone(await service.recover_opening(guild, 50, category["cat_key"]))
                    else:
                        with self.assertRaisesRegex(UserError, "odmówił"):
                            await service.open(guild, row)
                self.assertEqual(service.store.get(row["id"])["status"], "failed")
                self.assertFalse(service.store.occupancy(10, 50, category["cat_key"]))
                fresh = reserve(service.store, category, now_seconds())
                guild.create_text_channel = original_create
                opened = await service.open(guild, fresh)
                self.assertEqual(opened["status"], "open")
                self.assertEqual(guild.creations, 1)

    async def test_retry_recovers_created_channel_after_lost_acknowledgement(self):
        db = open_database()
        self.addCleanup(db.close)
        service = service_for(db)
        category = configure(service.store)
        guild = FakeGuild()
        row = reserve(service.store, category, now_seconds())
        original_create = guild.create_text_channel

        async def lost_acknowledgement(*args, **kwargs):
            await original_create(*args, **kwargs)
            raise discord.HTTPException(SimpleNamespace(status=502, reason="Bad Gateway"), "lost")

        guild.create_text_channel = AsyncMock(side_effect=lost_acknowledgement)
        with self.assertLogs("discordbot.ticket", level="WARNING"):
            with self.assertRaisesRegex(UserError, "ponowione"):
                await service.open(guild, row)
        self.assertEqual(service.store.get(row["id"])["status"], "creating")
        opened = await service.recover_opening(guild, 50, category["cat_key"])
        self.assertEqual((opened["status"], opened["channel_id"]), ("open", 70))
        self.assertEqual(guild.creations, 1)
        guild.create_text_channel.assert_awaited_once()

    async def test_parallel_submits_create_only_one_channel(self):
        db = open_database()
        self.addCleanup(db.close)
        service = service_for(db)
        category = configure(service.store)
        guild = FakeGuild()
        guild.channels[30].permissions_for = lambda _: discord.Permissions(manage_channels=True)
        original_create = guild.create_text_channel

        async def create_with_discord_permission_rule(*args, **kwargs):
            self.assertIsNone(kwargs["overwrites"][guild.me].manage_roles)
            return await original_create(*args, **kwargs)

        guild.create_text_channel = create_with_discord_permission_rule
        row = reserve(service.store, category, now_seconds())
        first, second = await asyncio.gather(service.open(guild, row), service.open(guild, row))
        self.assertEqual(first["channel_id"], second["channel_id"])
        self.assertEqual(first["status"], "open")
        self.assertEqual(guild.creations, 1)
        guild.channels[first["channel_id"]].send.assert_awaited_once()

    async def test_close_permissions_and_missing_intent(self):
        db = open_database()
        self.addCleanup(db.close)
        service = service_for(db, message_content=False)
        row = reserve(service.store, configure(service.store), now_seconds())
        service.store.set_channel(row["id"], 70)
        service.store.status(row["id"], "open")
        user = SimpleNamespace(id=51, roles=[])
        interaction = SimpleNamespace(guild=FakeGuild(), channel_id=70, user=user,
                                      permissions=discord.Permissions.none())
        self.assertFalse(can_close(row, 51))
        self.assertTrue(can_close(row, 51, staff=True))
        self.assertTrue(can_close(row, row["author_id"]))
        with self.assertRaisesRegex(UserError, "support"):
            await service.manage(interaction, row["id"], "close", "Powód")
        user.id = row["author_id"]
        with self.assertRaisesRegex(UserError, "Message Content"):
            await service.manage(interaction, row["id"], "close", "Powód")
        self.assertEqual(service.store.get(row["id"])["status"], "open")

    async def test_restart_reuses_sent_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tickets.sqlite"
            db = open_database(path)
            service = service_for(db)
            now = now_seconds()
            row = reserve(service.store, configure(service.store), now)
            service.store.set_channel(row["id"], 70)
            service.store.status(row["id"], "open")
            row = service.store.begin_close(service.store.get(row["id"]), 50, "Powód", now)
            guild = FakeGuild()
            room = guild.channels[70] = FakeChannel(70, guild, [history_message("Treść", fake_member(50), now)])
            destination = guild.channels[40] = FakeChannel(40, guild)
            service.logs = AsyncMock(return_value=destination)

            async def lost_acknowledgement(content, **kwargs):
                await destination.post(content, **kwargs)
                raise discord.HTTPException(SimpleNamespace(status=502, reason="Bad Gateway"), "lost")

            destination.send.side_effect = lost_acknowledgement
            with self.assertLogs("discordbot.ticket", level="WARNING"):
                with self.assertRaisesRegex(UserError, "transkryptu"):
                    await service.finish_close(guild, row)
            self.assertEqual(service.store.get(row["id"])["status"], "closing")
            db.close()

            db = open_database(path)
            try:
                restarted = service_for(db)
                restarted.logs = AsyncMock(return_value=destination)
                await restarted.finish_close(guild, restarted.store.get(row["id"]))
                self.assertEqual(restarted.store.get(row["id"])["status"], "closed")
                self.assertEqual(restarted.store.archive(row["archive_id"])["log_message_id"], destination.messages[0].id)
                destination.send.assert_awaited_once()
                self.assertEqual(room.edit.await_count, 2)
            finally:
                db.close()

    async def test_offline_activity_prevents_automatic_close(self):
        db = open_database()
        self.addCleanup(db.close)
        service = service_for(db)
        now = now_seconds()
        guild = FakeGuild()
        staff = guild.members[55] = fake_member(55, support=True)
        row = reserve(service.store, configure(service.store), now - 10000)
        service.store.set_channel(row["id"], 70)
        service.store.status(row["id"], "open")
        service.store.warn(row["id"], now - 10000, now - 7200)
        service.store.save_preferences(10, {"warn_hours": 1, "auto_close_hours": 1})
        guild.channels[70] = FakeChannel(70, guild, [history_message("Nowsza odpowiedź", staff, now - 60)])
        await service.maintain_one(guild, service.store.get(row["id"]), now)
        updated = service.store.get(row["id"])
        self.assertEqual(updated["status"], "open")
        self.assertEqual(updated["first_reply_at"], now - 60)
        self.assertIsNone(updated["warned_at"])

    async def test_public_log_channel_rejected(self):
        guild = FakeGuild()
        room = FakeChannel(40, guild)
        room.public = True
        with self.assertRaisesRegex(UserError, "@everyone"):
            check_private_logs(guild, room, {20})
