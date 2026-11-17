from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import discord
from discord.ext import commands

from commands.audit_activity import ActivityEvents


GUILD_ID = 123456789012345678
CHANNEL_ID = 223456789012345678
MESSAGE_ID = 323456789012345678
MEMBER_ID = 423456789012345678


class LogHarness(ActivityEvents, commands.Cog):
    def __init__(self):
        self.guild = SimpleNamespace(id=GUILD_ID)
        self.bot = SimpleNamespace(get_guild=lambda guild_id: self.guild,
                                   intents=SimpleNamespace(message_content=True))
        self.emit = AsyncMock()

    def enabled(self, guild_id):
        return guild_id == GUILD_ID


def payload(**changes):
    event = dict(guild_id=GUILD_ID, channel_id=CHANNEL_ID, message_id=MESSAGE_ID)
    return SimpleNamespace(**(event | changes))


def message(**changes):
    record = dict(id=MESSAGE_ID, author=SimpleNamespace(id=MEMBER_ID, display_name="Ola"),
                  content="Treść", attachments=[], embeds=[], edited_at=None)
    return SimpleNamespace(**(record | changes))


def fields(log):
    return {field.name: field.value for field in log.fields}


def voice(channel_id=None, **changes):
    channel = SimpleNamespace(id=channel_id) if channel_id else None
    return SimpleNamespace(channel=channel, session_id="voice-session", **changes)


class ActivityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.logs = LogHarness()

    def last_log(self):
        args = self.logs.emit.await_args
        self.assertIs(args.args[0], self.logs.guild)
        return args.args[1]

    def test_cog_discovers_mixin_listeners_without_logging_message_send(self):
        listeners = {name for name, _ in self.logs.get_listeners()}
        self.assertIn("on_raw_message_delete", listeners)
        self.assertIn("on_voice_state_update", listeners)
        self.assertIn("on_raw_reaction_clear", listeners)
        self.assertNotIn("on_message", listeners)

    async def test_delete_cached_and_uncached_with_metadata_and_safe_preview(self):
        photo = SimpleNamespace(id=10, filename="zdjęcie.png", size=1024, url="https://example.com/?secret=123")
        await self.logs.on_raw_message_delete(payload(cached_message=message(
            content="@everyone **tekst**", attachments=[photo],
        )))
        cached = fields(self.last_log())
        self.assertIn(str(MEMBER_ID), cached["Autor"])
        self.assertIn("@\u200beveryone", cached["Treść"])
        self.assertIn("zdjęcie.png", cached["Załączniki"])
        self.assertNotIn("secret", cached["Załączniki"])
        self.assertEqual(self.logs.emit.await_args.kwargs["source_id"], CHANNEL_ID)

        await self.logs.on_raw_message_delete(payload(cached_message=None))
        uncached = fields(self.last_log())
        self.assertIn("niedostępna", uncached["Treść"])
        self.assertIn(str(MESSAGE_ID), uncached["ID wiadomości"])
        self.assertEqual(uncached["Autor"], "Nieznany")

    async def test_bulk_log_is_bounded_and_keeps_ids(self):
        ids = set(range(MESSAGE_ID, MESSAGE_ID + 100))
        cached = [message(id=mid, content="*" * 2000) for mid in sorted(ids)]
        await self.logs.on_raw_bulk_message_delete(payload(message_ids=ids, cached_messages=cached))
        embed = self.last_log()
        info = fields(embed)
        self.assertEqual(info["Liczba wiadomości"], "100")
        self.assertIn(str(MESSAGE_ID + 99), info["ID wiadomości 91–100"])
        self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))
        self.assertLessEqual(len(embed), 6000)
        self.assertEqual(sum(field.name.startswith("Podgląd") for field in embed.fields), 4)

    async def test_private_match_thread_redacts_message_previews(self):
        lobby = SimpleNamespace(contains_thread=lambda guild_id, channel_id:
                                (guild_id, channel_id) == (GUILD_ID, CHANNEL_ID))
        self.logs.bot.get_cog = lambda name: SimpleNamespace(lobby=lobby) if name == "Tournaments" else None
        record = message(content="tajne hasło turnieju")
        await self.logs.on_raw_message_delete(payload(cached_message=record))
        self.assertIn("Prywatne lobby", fields(self.last_log())["Treść"])
        await self.logs.on_raw_bulk_message_delete(payload(message_ids={MESSAGE_ID}, cached_messages=[record]))
        self.assertFalse(any(name.startswith("Podgląd") for name in fields(self.last_log())))
        await self.logs.on_raw_message_edit(payload(cached_message=record, data={
            "content": "nowe hasło turnieju", "edited_timestamp": discord.utils.utcnow().isoformat(),
        }))
        self.assertIn("prywatnym lobby", fields(self.last_log())["Podgląd treści"])

    async def test_edit_ignores_automatic_update_with_equivalent_cached_attachments(self):
        before = message(attachments=[SimpleNamespace(id=100, filename="a.png", size=40, description=None)])
        data = {"content": before.content, "attachments": [{"id": "100", "filename": "a.png", "size": 40}],
                "embeds": [{"title": "Podgląd linku"}]}
        await self.logs.on_raw_message_edit(payload(data=data, cached_message=before))
        self.logs.emit.assert_not_awaited()

        await self.logs.on_raw_message_edit(payload(
            data=data | {"content": "Po edycji", "attachments": []}, cached_message=before,
        ))
        info = fields(self.last_log())
        self.assertEqual(info["Treść przed"], "Treść")
        self.assertEqual(info["Treść po"], "Po edycji")
        self.assertIn("a.png", info["Załączniki przed"])
        self.assertEqual(info["Załączniki po"], "Brak załączników")

    async def test_uncached_edits_only_log_fresh_timestamps_once(self):
        now = discord.utils.utcnow()
        data = {"content": "Nowa treść", "author": {"id": str(MEMBER_ID)}}
        await self.logs.on_raw_message_edit(payload(data=data | {
            "edited_timestamp": (now - timedelta(hours=1)).isoformat(),
        }, cached_message=None))
        self.logs.emit.assert_not_awaited()
        recent = payload(data=data | {"edited_timestamp": now.isoformat()}, cached_message=None)
        await self.logs.on_raw_message_edit(recent)
        await self.logs.on_raw_message_edit(recent)
        self.logs.emit.assert_awaited_once()
        self.assertIn("Niedostępna", fields(self.last_log())["Treść przed"])

    async def test_no_message_content_intent_keeps_edit_and_delete_metadata_only(self):
        self.logs.bot.intents.message_content = False
        before = message(content="Treść prywatna")
        await self.logs.on_raw_message_delete(payload(cached_message=before))
        self.assertNotIn("Treść prywatna", fields(self.last_log())["Treść"])
        await self.logs.on_raw_message_edit(payload(
            cached_message=before,
            data={"edited_timestamp": discord.utils.utcnow().isoformat()},
        ))
        self.assertNotIn("Treść po", fields(self.last_log()))
        self.assertEqual(self.logs.emit.await_count, 2)

    async def test_ticket_panel_edit_is_ignored_with_or_without_a_cache(self):
        bot_user = SimpleNamespace(id=MEMBER_ID + 1)
        self.logs.bot.user = bot_user
        data = {"edited_timestamp": discord.utils.utcnow().isoformat(), "content": "", "components": [{}]}
        await self.logs.on_raw_message_edit(payload(
            data=data | {"author": {"id": str(bot_user.id), "bot": True}}, cached_message=None,
        ))
        await self.logs.on_raw_message_edit(payload(
            data=data, cached_message=message(author=bot_user, content="Stara treść"),
        ))
        self.logs.emit.assert_not_awaited()

        await self.logs.on_raw_message_edit(payload(
            data=data | {"author": {"id": str(MEMBER_ID)}, "content": "Zmieniono treść"}, cached_message=None,
        ))
        self.logs.emit.assert_awaited_once()

    async def test_voice_join_flags_move_and_leave(self):
        member = SimpleNamespace(id=MEMBER_ID, display_name="Ola", guild=self.logs.guild)
        with patch("commands.audit_activity.monotonic", side_effect=[10, 83, 90]):
            await self.logs.on_voice_state_update(member, voice(), voice(CHANNEL_ID))
            self.assertIn("Dołączono", self.last_log().title)
            await self.logs.on_voice_state_update(member, voice(CHANNEL_ID), voice(CHANNEL_ID, self_stream=True))
            self.assertIn("Rozpoczęto transmisję", fields(self.last_log())["Zmiany"])
            await self.logs.on_voice_state_update(member, voice(CHANNEL_ID), voice(CHANNEL_ID + 1))
            self.assertEqual(fields(self.last_log())["Czas na poprzednim kanale"], "00:01:13")
            await self.logs.on_voice_state_update(member, voice(CHANNEL_ID + 1), voice())
            self.assertIn("Opuszczono", self.last_log().title)
            self.assertEqual(fields(self.last_log())["Czas na poprzednim kanale"], "00:00:07")

    async def test_reaction_removal_does_not_treat_owner_as_the_actor(self):
        await self.logs.on_raw_reaction_remove(payload(user_id=MEMBER_ID, emoji=discord.PartialEmoji(name="👍")))
        info = fields(self.last_log())
        self.assertIn(str(MEMBER_ID), info["Właściciel reakcji"])
        self.assertNotIn("Wykonawca", info)
        self.assertEqual(info["Reakcja"], "👍")

    async def test_dm_and_disabled_guild_are_skipped(self):
        for guild_id in (None, GUILD_ID + 1):
            await self.logs.on_raw_message_delete(payload(guild_id=guild_id, cached_message=None))
        self.logs.emit.assert_not_awaited()
