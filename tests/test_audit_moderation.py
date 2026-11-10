from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

import discord
from discord.ext import commands

from commands.audit_moderation import ModerationEvents, moderation_embed


NOW = datetime(2026, 11, 6, 20, tzinfo=timezone.utc)


def entry(action, *, changes=(), reason=None, options=None, actor=123, target=456):
    guild = SimpleNamespace(id=98, _state=None, get_member=lambda _: None, get_channel_or_thread=lambda _: None)
    return discord.AuditLogEntry(
        users={}, integrations={}, app_commands={}, automod_rules={}, webhooks={}, guild=guild,
        data={
            "id": str(discord.utils.time_snowflake(NOW)),
            "action_type": getattr(action, "value", action),
            "user_id": str(actor) if actor else None,
            "target_id": str(target) if target else None,
            "changes": list(changes), "reason": reason, "options": options,
        },
    )


def fields(embed):
    return {field.name: field.value for field in embed.fields}


class ModerationEmbedTests(unittest.TestCase):
    def test_ban_uses_audit_actor_even_without_a_cached_user(self):
        data = entry(discord.AuditLogAction.ban, reason="@everyone **spam**")
        self.assertIsNone(data.user)
        embed, channel = moderation_embed(data)
        info = fields(embed)
        self.assertIsNone(channel)
        self.assertIn("Zbanowano", embed.title)
        self.assertIn("<@123>", info["Wykonawca"])
        self.assertIn("<@456>", info["Dotyczy"])
        self.assertNotIn("@everyone", info["Powód"])
        self.assertIn(r"\*\*spam", info["Powód"])

    def test_timeout_applied_changed_and_removed(self):
        until = NOW + timedelta(hours=1)
        later = until + timedelta(hours=1)
        for old, new, title, current_field, prior_field in (
            (None, until, "Nałożono przerwę", True, False),
            (until, later, "Zmieniono czas przerwy", True, True),
            (until, None, "Cofnięto przerwę", False, True),
        ):
            with self.subTest(title=title):
                change = {"key": "communication_disabled_until"}
                if old:
                    change["old_value"] = old.isoformat()
                if new:
                    change["new_value"] = new.isoformat()
                data = entry(discord.AuditLogAction.member_update, changes=(change,))
                embed, _ = moderation_embed(data)
                info = fields(embed)
                self.assertIn(title, embed.title)
                self.assertIn("<@123>", info["Wykonawca"])
                self.assertEqual("Przerwa do" in info, current_field)
                self.assertEqual("Poprzedni termin" in info, prior_field)

    def test_message_moderation_reports_audit_count_and_channel_without_guessing_message_id(self):
        embed, channel = moderation_embed(entry(
            discord.AuditLogAction.message_delete, options={"count": "2", "channel_id": "77"},
        ))
        info = fields(embed)
        self.assertEqual(channel, 77)
        self.assertIn("<#77>", info["Kanał"])
        self.assertIn("<@456>", info["Autor wiadomości"])
        self.assertEqual(info["Liczba pozycji"], "2")
        self.assertNotIn("ID wiadomości", info)

    def test_unknown_action_has_label_and_redacts_sensitive_changes(self):
        embed, _ = moderation_embed(entry(16, changes=(
            {"key": "api_token", "new_value": "hidden-value"},
            {"key": "name", "old_value": "Stara", "new_value": "Nowa"},
        )))
        info = fields(embed)
        self.assertIn("kolejność kanałów", embed.title)
        self.assertIn("Stara → Nowa", info["Przed → po"])
        self.assertNotIn("hidden-value", info["Przed → po"])

    def test_permissions_list_the_actual_flags_added_and_removed(self):
        guild = SimpleNamespace(id=98)
        data = SimpleNamespace(
            id=1, guild=guild, action=discord.AuditLogAction.role_update, created_at=NOW,
            before={"permissions": discord.Permissions(view_channel=True)},
            after={"permissions": discord.Permissions(send_messages=True)},
            user=None, user_id=123, target=discord.Object(id=456), extra=None, reason=None,
        )
        embed, _ = moderation_embed(data)
        change = fields(embed)["Przed → po"]
        self.assertIn("+ send messages", change)
        self.assertIn("− read messages", change)


class ModerationListenerTests(unittest.IsolatedAsyncioTestCase):
    async def test_listener_is_registered_and_deduplicates_audit_ids(self):
        class LogCog(ModerationEvents, commands.Cog):
            pass

        logs = LogCog()
        logs.enabled = Mock(return_value=True)
        logs.emit = AsyncMock()
        self.assertIn("on_audit_log_entry_create", {name for name, _ in logs.get_listeners()})
        data = entry(discord.AuditLogAction.ban)
        await logs.on_audit_log_entry_create(data)
        await logs.on_audit_log_entry_create(data)
        logs.emit.assert_awaited_once()

    async def test_disabled_guild_has_no_audit_output(self):
        logs = ModerationEvents()
        logs.enabled = Mock(return_value=False)
        logs.emit = AsyncMock()
        await logs.on_audit_log_entry_create(entry(discord.AuditLogAction.kick))
        logs.emit.assert_not_awaited()
