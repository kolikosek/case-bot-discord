from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from commands.ack_service import Acknowledgements, emoji_key
from commands.ack_store import AckStore, GRACE_SECONDS, READ_SECONDS
from utils.common import UserError
from utils.config import open_database


def http_error(kind, status):
    return kind(SimpleNamespace(status=status, reason="test"), {"message": "test", "code": 0})


class Discipline:
    def __init__(self):
        self.events = {}
        self.store = SimpleNamespace(settings=lambda _: {"enabled": True}, event=lambda guild, key: self.events.get(key))
        self.validate_configuration = lambda _: None

    async def record(self, guild, user, key, kind, reason, actor, *, guard=None):
        if guard and not guard():
            return None
        return self.events.setdefault(key, {"outcome": "warn", "role_applied": True,
            "role_status": "applied", "state": {"warns": 1, "minuses": 0}})


class AcknowledgementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.stamp = 1000
        self.discipline = Discipline()
        self.guild = SimpleNamespace(id=1, owner_id=999, me=SimpleNamespace(top_role=100))
        self.members = {value: SimpleNamespace(id=value, bot=False, top_role=1, roles=[], send=AsyncMock()) for value in (10, 11)}
        self.guild.fetch_member = AsyncMock(side_effect=lambda value: self.members[value])

        async def members(**kwargs):
            for member in self.members.values():
                yield member
        self.guild.fetch_members = members
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id, self.channel.guild, self.channel.type = 20, self.guild, discord.ChannelType.news
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.report = MagicMock(spec=discord.TextChannel)
        self.report.id, self.report.guild, self.report.type = 21, self.guild, discord.ChannelType.text
        self.report.permissions_for.return_value = discord.Permissions.all()
        self.reactors = {discord.ReactionType.normal: set(), discord.ReactionType.burst: set()}
        self.reaction = SimpleNamespace(emoji="✅")

        async def users(*, limit, type):
            self.assertIsNone(limit)
            for user in self.reactors[type]:
                yield SimpleNamespace(id=user)
        self.reaction.users = users
        self.message = SimpleNamespace(id=30, reactions=[self.reaction], add_reaction=AsyncMock())
        self.channel.fetch_message = AsyncMock(return_value=self.message)
        self.messages, self.sends = [], []

        async def history(**kwargs):
            for message in reversed(self.messages[-kwargs["limit"]:]):
                yield message

        async def send(**kwargs):
            self.sends.append(kwargs)
            message = SimpleNamespace(id=100 + len(self.messages), author=SimpleNamespace(id=900),
                embeds=[kwargs["embed"]], created_at=datetime.fromtimestamp(self.stamp, tz=timezone.utc))
            self.messages.append(message)
            return message
        self.report.history.side_effect = history
        self.report.send = AsyncMock(side_effect=send)
        self.guild.get_channel = lambda value: {20: self.channel, 21: self.report}.get(value)
        self.bot = SimpleNamespace(db=self.db, user=SimpleNamespace(id=900), intents=SimpleNamespace(members=True),
            get_guild=lambda _: self.guild, get_cog=lambda _: self.discipline)
        self.cog = Acknowledgements(self.bot)
        self.cog.now = lambda: self.stamp
        self.addAsyncCleanup(self.cog.cog_unload)

    def create(self, users=(10, 11)):
        return self.cog.store.create(1, 99, 20, 30, 21, "✅", emoji_key("✅"), None, users, now=1000)

    def interaction(self):
        response = SimpleNamespace(done=False, type=None)
        response.is_done = lambda: response.done

        async def defer(**kwargs):
            response.done = True
            response.type = discord.InteractionResponseType.deferred_channel_message
        response.defer = AsyncMock(side_effect=defer)
        return SimpleNamespace(guild=self.guild, guild_id=1, user=SimpleNamespace(id=99),
            permissions=SimpleNamespace(administrator=True), response=response, edit_original_response=AsyncMock())

    async def test_24h_report_real_mentions_burst_ack_then_full_two_hour_grace_and_once_only_warning(self):
        campaign = self.create()
        self.reactors[discord.ReactionType.burst].add(11)
        self.stamp = campaign["read_deadline"] - 1
        await self.cog.process(campaign)
        self.assertEqual(self.sends, [])
        self.stamp += 1
        await self.cog.process(campaign)
        self.assertEqual(self.sends[0]["content"], "<@10>")
        self.assertEqual([user.id for user in self.sends[0]["allowed_mentions"].users], [10])
        self.assertFalse(self.sends[0]["allowed_mentions"].everyone)
        row = self.cog.store.members(campaign["id"], "reminded")[0]
        self.assertEqual(row["grace_deadline"], self.stamp + GRACE_SECONDS)
        self.members[10].send.assert_awaited_once()
        self.members[11].send.assert_not_awaited()
        self.stamp = row["grace_deadline"] - 1
        await self.cog.process(campaign)
        self.assertFalse(self.discipline.events)
        self.stamp += 1
        await self.cog.process(campaign)
        await self.cog.process(campaign)
        self.assertEqual(len(self.discipline.events), 1)
        self.assertEqual(len(self.sends), 2)
        self.assertEqual(self.cog.store.counts(campaign["id"]), {"ack": 1, "punished": 1})

    async def test_check_now_skips_initial_wait_and_preserves_full_reminder_window(self):
        campaign = self.create()
        campaign_id = campaign["id"]
        self.reactors[discord.ReactionType.normal].add(11)
        self.stamp += 60
        self.assertLess(self.stamp, campaign["read_deadline"])

        await self.cog.check_now(self.interaction(), campaign_id)

        current = self.cog.store.get(1, campaign_id)
        self.assertEqual(current["phase"], "grace")
        self.assertEqual(self.cog.store.counts(campaign_id), {"ack": 1, "reminded": 1})
        self.assertEqual([report["content"] for report in self.sends], ["<@10>"])
        self.members[10].send.assert_awaited_once()
        self.members[11].send.assert_not_awaited()
        deadline = self.cog.store.members(campaign_id, "reminded")[0]["grace_deadline"]
        self.assertEqual(deadline, self.stamp + GRACE_SECONDS)

        self.stamp = deadline - 1
        with self.assertRaises(UserError):
            await self.cog.check_now(self.interaction(), campaign_id)
        self.assertEqual(self.cog.store.members(campaign_id, "reminded")[0]["grace_deadline"], deadline)
        await self.cog.process(current)
        self.assertFalse(self.discipline.events)

        self.stamp = deadline
        await self.cog.process(current)
        self.assertEqual(len(self.discipline.events), 1)
        self.assertEqual(self.cog.store.counts(campaign_id), {"ack": 1, "punished": 1})
        self.members[10].send.assert_awaited_once()

    async def test_offline_late_reminder_and_blocked_dm_still_get_fresh_two_hours_after_restart(self):
        campaign = self.create((10,))
        self.members[10].send.side_effect = http_error(discord.Forbidden, 403)
        self.stamp = campaign["read_deadline"] + 10 * 3600
        await self.cog.process(campaign)
        row = self.cog.store.members(campaign["id"])[0]
        self.assertEqual(row["dm_status"], "blocked")
        self.assertEqual(row["grace_deadline"], self.stamp + GRACE_SECONDS)
        restarted = Acknowledgements(self.bot)
        restarted.now = lambda: self.stamp
        self.addAsyncCleanup(restarted.cog_unload)
        self.stamp = row["grace_deadline"]
        # Simulate a crash after the discipline commit, before AckStore writes
        # its participant/report rows. A later reaction must not hide the event.
        self.discipline.events[f"ack:{campaign['id']}:10"] = {"outcome": "warn", "role_applied": True,
            "role_status": "applied", "state": {"warns": 1, "minuses": 0}}
        self.reactors[discord.ReactionType.normal].add(10)
        restarted.cancel_campaign(1, campaign["id"], "Ogłoszenie usunięto")
        self.assertEqual(len(restarted.store.work(now=self.stamp)), 1)
        await restarted.process(campaign)
        await restarted.process(campaign)
        self.members[10].send.assert_awaited_once()
        self.assertEqual(len(self.discipline.events), 1)
        self.assertEqual(restarted.store.counts(campaign["id"]), {"punished": 1})

    async def test_sticky_on_time_and_known_late_reactions_and_unknown_offline_reaction_persist(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "ack.sqlite3")
            db = open_database(path)
            store = AckStore(db)
            campaign = store.create(1, 99, 20, 30, 21, "✅", emoji_key("✅"), None, (10, 11, 12), now=1000)
            for user in (10, 11, 12):
                store.begin_reminder(campaign["id"], user, now=1000 + READ_SECONDS)
            end = 1000 + READ_SECONDS + GRACE_SECONDS
            store.acknowledge(campaign["id"], [10], now=end - 1)
            store.acknowledge(campaign["id"], [11], now=end)
            db.close()
            db = open_database(path)
            try:
                store = AckStore(db)
                store.acknowledge(campaign["id"], (11, 12), now=end + 1, from_scan=True)
                self.assertEqual(store.counts(campaign["id"]), {"ack": 2, "reminded": 1})
                store.punished(campaign, 11, {"outcome": "degrade", "role_status": "boundary", "boundary": True}, now=end + 1)
                store.punished(campaign, 11, {"outcome": "degrade"}, now=end + 2)
                rows = store.reports(campaign["id"], now=end + 2)
                self.assertEqual(len(rows), 1)
                self.assertIn("Nie wykonano degradacji", rows[0]["body"])
            finally:
                db.close()

    async def test_failed_source_scan_never_punishes_and_deleted_source_cancels(self):
        campaign = self.create((10,))
        self.stamp = campaign["read_deadline"] + GRACE_SECONDS + 1
        self.channel.fetch_message.side_effect = http_error(discord.HTTPException, 503)
        await self.cog.process(campaign)
        self.assertFalse(self.discipline.events)
        self.assertEqual(self.cog.store.counts(campaign["id"]), {"pending": 1})
        self.channel.fetch_message.side_effect = http_error(discord.NotFound, 404)
        await self.cog.process(campaign)
        self.assertEqual(self.cog.store.get(1, campaign["id"])["status"], "cancelled")
        self.assertFalse(self.discipline.events)

    async def test_cancellation_while_waiting_for_discipline_guard_prevents_event(self):
        campaign = self.create((10,))
        self.stamp = campaign["read_deadline"]
        await self.cog.process(campaign)
        self.stamp += GRACE_SECONDS
        original = self.discipline.record

        async def record(*args, **kwargs):
            self.cog.store.cancel(1, campaign["id"])
            return await original(*args, **kwargs)
        self.discipline.record = record
        await self.cog.process(campaign)
        self.assertFalse(self.discipline.events)
        self.assertEqual(self.cog.store.counts(campaign["id"]), {"skipped": 1})

    async def test_uncertain_report_delivery_reconciles_marker_before_any_dm_and_without_second_ping(self):
        campaign = self.create((10,))
        self.stamp = campaign["read_deadline"]
        original = self.report.send.side_effect

        async def send(**kwargs):
            await original(**kwargs)
            raise TimeoutError("response lost")
        self.report.send.side_effect = send
        await self.cog.process(campaign)
        self.members[10].send.assert_not_awaited()
        self.assertEqual(len(self.sends), 1)
        self.report.send.side_effect = original
        self.stamp += 61
        await self.cog.process(campaign)
        self.assertEqual(len(self.sends), 1)
        self.members[10].send.assert_awaited_once()

    async def test_start_news_channel_full_audience_and_paginated_status_embeds(self):
        self.members[12] = SimpleNamespace(id=12, bot=True, top_role=1, roles=[])
        self.members[13] = SimpleNamespace(id=13, bot=False, top_role=101, roles=[])
        campaign = await self.cog.start(self.interaction(), "https://discord.com/channels/1/20/30", self.report)
        self.assertEqual([row["user_id"] for row in self.cog.store.members(campaign["id"])], [10, 11])
        for index in range(11):
            self.cog.store.create(1, 99, 20, 100 + index, 21, "✅", emoji_key("✅"), None, (10,), now=1000)
        interaction = self.interaction()
        await self.cog.show(interaction, page=3)
        result = interaction.edit_original_response.call_args.kwargs
        embed = result["embed"]
        self.assertLess(len(embed), 6000)
        self.assertEqual(len(embed.fields), 2)
        self.assertIn("3/3", embed.description)
        self.assertTrue(result["view"].next.disabled)
        interaction.response.edit_message = AsyncMock()
        await result["view"].previous.callback(interaction)
        page_two = interaction.response.edit_message.call_args.kwargs["embed"]
        self.assertIn("2/3", page_two.description)


if __name__ == "__main__":
    unittest.main()
