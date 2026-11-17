from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from commands.ack_store import AckStore
from commands.battle_store import BattleStore
from commands.community import Community, overview_page
from commands.ticket_store import TicketStore
from utils.config import open_database


class CommunityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        TicketStore(self.db)
        BattleStore(SimpleNamespace(db=self.db))
        self.ack = AckStore(self.db)
        self.member = SimpleNamespace(id=2, roles=[])
        self.visible = SimpleNamespace(id=10, permissions_for=lambda _: SimpleNamespace(
            view_channel=True, read_message_history=True))
        self.hidden = SimpleNamespace(id=11, permissions_for=lambda _: SimpleNamespace(
            view_channel=False, read_message_history=False))
        self.channels = {channel.id: channel for channel in (self.visible, self.hidden)}
        self.guild = SimpleNamespace(id=1, name="Serwer", rules_channel=self.visible,
                                     get_channel=self.channels.get, get_channel_or_thread=self.channels.get,
                                     get_role=lambda role_id: SimpleNamespace(id=role_id))

    async def test_guide_links_verify_first_and_exposes_actions_after_verification(self):
        verification = dict(enabled=1, role_id=40, channel_id=10, message_id=101)
        cogs = {
            "Verification": SimpleNamespace(settings=lambda _: verification),
            "LookingForGroup": SimpleNamespace(get_settings=lambda _: {"channel_id": 10}),
        }
        bot = SimpleNamespace(db=self.db, get_cog=cogs.get, settings=lambda _: {"tickets_enabled": True})
        TicketStore(self.db).save_panel(1, 10, 102)
        guide = Community(bot)
        response = SimpleNamespace(is_done=lambda: False, send_message=AsyncMock())
        interaction = SimpleNamespace(guild=self.guild, guild_id=1, user=self.member, response=response,
                                      permissions=SimpleNamespace(administrator=False))
        await guide.show_guide(interaction)
        sent = response.send_message.call_args.kwargs
        self.assertTrue(sent["ephemeral"])
        self.assertEqual([item.label for item in sent["view"].children], ["Otwórz weryfikację"])

        # A member can open the guide immediately after the role grant, before the cache updates.
        await guide.show_guide(interaction, verified=True)
        sent = response.send_message.call_args.kwargs
        buttons = {item.label: item.url for item in sent["view"].children}
        self.assertEqual(buttons["Otwórz zgłoszenie"], "https://discord.com/channels/1/10/102")
        self.assertIn("Zasady", buttons)
        self.assertIn("Pomoc i komendy", buttons)
        self.assertIn("Powiadomienia o ekipach", buttons)

    async def test_overview_filters_by_participation_access_and_status(self):
        for message_id in range(101, 109):
            self.ack.create(1, 9, 10, message_id, 10, "✅", "✅", None, [2], now=message_id)
        self.ack.acknowledge(8, [2], now=109)
        self.ack.create(1, 9, 10, 999, 10, "✅", "✅", None, [3], now=10)
        self.ack.create(1, 9, 11, 998, 10, "✅", "✅", None, [2], now=10)
        self.ack.create(2, 9, 10, 997, 10, "✅", "✅", None, [2], now=10)
        with self.db:
            self.db.execute("""INSERT INTO case_battles
                (id,guild_id,owner_id,channel_id,message_id,format,mode,cases_json,cost,status,
                 seed,seed_commit,created_at,expires_at)
                VALUES (70,1,2,10,700,'1v1','standard','[]',1,'waiting','a','b',0,500)""")
            self.db.execute("INSERT INTO case_battle_players (battle_id,user_id,seat,team) VALUES (70,2,0,0)")
            self.db.execute("INSERT INTO ticket_categories VALUES (1,'a','Pomoc',3,4,5,1,'[]')")
            self.db.execute("""INSERT INTO tickets
                (number,form_id,guild_id,author_id,cat_key,channel_id,controls_id,status,created_at,last_activity,answers)
                VALUES (8,'form',1,2,'a',10,800,'open',0,0,'{}')""")
        embed, more = overview_page(self.db, self.guild, self.member, now=200)
        self.assertIn("/800", embed.fields[0].value)
        self.assertIn("/700", embed.fields[1].value)
        self.assertEqual(embed.fields[2].value.count("Otwórz ogłoszenie"), 5)
        self.assertTrue(more)
        embed, more = overview_page(self.db, self.guild, self.member, page=1, now=200)
        self.assertEqual(embed.fields[2].value.count("Otwórz ogłoszenie"), 2)
        self.assertIn("/107", embed.fields[2].value)
        self.assertNotIn("/108", embed.fields[2].value)
        self.assertFalse(more)
