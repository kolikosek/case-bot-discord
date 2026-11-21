import argparse
import asyncio
import logging

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from commands.game_store import GameStore
from utils.common import RateLimiter, SafeTree, log_error, migrate
from utils.config import Config, ConfigError, load_config, open_database


LOG = logging.getLogger("discordbot")
EXTENSIONS = ("commands.admin", "commands.giveaway", "commands.economy", "commands.cases",
              "commands.battles", "commands.ticket", "commands.server_logs", "commands.temp_voice",
              "commands.casino", "commands.discipline", "commands.reputation", "commands.workshop", "commands.shop",
              "commands.ack_service", "commands.read_confirmations", "commands.music", "commands.verification",
              "commands.heists", "commands.lfg", "commands.events", "commands.suggestions", "commands.community",
              "commands.tournaments", "commands.map_veto")
DEFAULTS = {
    "giveaways_enabled": True,
    "tickets_enabled": True,
    "giveaway_role_id": None,
    "economy_enabled": True,
    "cases_enabled": True,
}

SETTINGS_TABLE = """CREATE TABLE {name} (
    guild_id INTEGER PRIMARY KEY,
    giveaways_enabled INTEGER NOT NULL DEFAULT 1 CHECK(giveaways_enabled IN (0, 1)),
    tickets_enabled INTEGER NOT NULL DEFAULT 1 CHECK(tickets_enabled IN (0, 1)),
    giveaway_role_id INTEGER,
    economy_enabled INTEGER NOT NULL DEFAULT 1 CHECK(economy_enabled IN (0, 1)),
    cases_enabled INTEGER NOT NULL DEFAULT 1 CHECK(cases_enabled IN (0, 1))
);"""


def initialize_settings(db):
    migrate(db, "common", 1, SETTINGS_TABLE.format(name="guild_settings"))
    columns = {row[1] for row in db.execute("PRAGMA table_info(guild_settings)")}
    desired = ("guild_id", *DEFAULTS)
    selected = [name if name in columns else ("NULL" if DEFAULTS.get(name) is None else "1") for name in desired]
    migrate(db, "common", 2, SETTINGS_TABLE.format(name="guild_settings_updated") +
            "INSERT INTO guild_settings_updated (" + ",".join(desired) + ") SELECT " +
            ",".join(selected) + " FROM guild_settings;\n" +
            "DROP TABLE guild_settings; ALTER TABLE guild_settings_updated RENAME TO guild_settings;")


def organize_commands(tree):
    setup = tree.remove_command("setup")
    tree.get_command("config").add_command(setup)

    for name in ("gramy", "start"):
        command = tree.remove_command(f"{name}-ustawienia")
        if command is not None:
            command.name = name
            tree.get_command("config").add_command(command)

    voice = tree.remove_command("voice")
    if voice is not None:
        tree.get_command("config").add_command(voice)

    verification = tree.remove_command("weryfikacja")
    if verification is not None:
        tree.get_command("config").add_command(verification)

    reputation = tree.remove_command("oceny")
    if reputation is not None:
        tree.get_command("config").add_command(reputation)

    acknowledgements = tree.remove_command("odczyt-ustawienia")
    if acknowledgements is not None:
        acknowledgements.name = "odczyt"
        tree.get_command("config").add_command(acknowledgements)

    battles = tree.remove_command("bitwy")
    if battles is not None:
        tree.get_command("skrzynki").add_command(battles)

    ticket = tree.get_command("ticket")
    # These actions remain in persistent ticket controls, keeping slash discovery short.
    for action in ("claim", "transfer", "add", "remove", "category-change", "priority", "close", "reopen", "delete"):
        ticket.remove_command(action)


class DiscordBot(commands.Bot):
    def __init__(self, config: Config):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        intents.guild_messages = True
        intents.guild_reactions = True
        intents.moderation = True
        intents.members = config.members_intent
        intents.message_content = config.message_content
        super().__init__(
            command_prefix=(),
            help_command=None,
            tree_cls=SafeTree,
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
            allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=False, private_channel=False),
            allowed_installs=app_commands.AppInstallationType(guild=True, user=False),
        )
        self.config = config
        self.rate_limiter = RateLimiter()
        self.http_session = None
        self.db = open_database(config.db_path)
        try:
            initialize_settings(self.db)
            self.game_store = GameStore(self.db)
        except BaseException:
            self.db.close()
            raise

    def settings(self, guild_id: int):
        row = self.db.execute("SELECT * FROM guild_settings WHERE guild_id=?", (guild_id,)).fetchone()
        return {name: row[name] if row is not None else value for name, value in DEFAULTS.items()}

    def save_settings(self, guild_id: int, changes: dict):
        values = self.settings(guild_id)
        values.update(changes)
        with self.db:
            self.db.execute("""INSERT INTO guild_settings
                (guild_id, giveaways_enabled, tickets_enabled, giveaway_role_id, economy_enabled, cases_enabled)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                giveaways_enabled=excluded.giveaways_enabled,
                tickets_enabled=excluded.tickets_enabled, giveaway_role_id=excluded.giveaway_role_id,
                economy_enabled=excluded.economy_enabled, cases_enabled=excluded.cases_enabled""",
                (guild_id, *(values[name] for name in DEFAULTS)))
        return values

    async def prepare_extensions(self):
        self.http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
        for extension in EXTENSIONS:
            await self.load_extension(extension)
        organize_commands(self.tree)

    async def setup_hook(self):
        await self.prepare_extensions()
        if self.config.sync_commands:
            await self.sync_application_commands()

    async def sync_application_commands(self):
        if self.config.guild_id:
            guild = discord.Object(self.config.guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            LOG.info("Zsynchronizowano %d głównych komend na serwerze testowym.", len(synced))
            active_names = {command.name for command in self.tree.get_commands(type=discord.AppCommandType.chat_input)}
            await self.clear_slash_registrations(guild=None, keep=active_names)
            return

        synced = await self.tree.sync()
        LOG.info("Zsynchronizowano %d głównych komend globalnie.", len(synced))
        try:
            async for guild in self.fetch_guilds(limit=None, with_counts=False):
                await self.clear_slash_registrations(guild=guild)
        except discord.HTTPException as error:
            log_error(LOG, "Nie udało się sprawdzić lokalnych rejestracji komend", error)

    async def clear_slash_registrations(self, *, guild, keep=frozenset()):
        try:
            registered = await self.tree.fetch_commands(guild=guild)
        except discord.HTTPException as error:
            log_error(LOG, "Nie udało się odczytać rejestracji do czyszczenia", error)
            return

        removed = 0
        for command in registered:
            if (command.application_id != self.application_id
                    or command.type != discord.AppCommandType.chat_input or command.name in keep):
                continue
            try:
                await command.delete()
                removed += 1
            except discord.NotFound:
                pass
            except discord.HTTPException as error:
                log_error(LOG, "Nie udało się usunąć starszej rejestracji komendy", error)
        if removed:
            LOG.info("Usunięto %d starych rejestracji (%s).", removed,
                     f"serwer {guild.id}" if guild else "globalne")

    async def on_message(self, message):
        # Wiadomości trafiają do nasłuchu aktywności ticketów przez rozszerzenie.
        # Nie uruchamiamy komend tekstowych.
        pass

    async def on_ready(self):
        LOG.info("Bot online. Liczba serwerów: %d.", len(self.guilds))

    async def close(self):
        try:
            await super().close()
        finally:
            if self.http_session is not None:
                await self.http_session.close()
                self.http_session = None
            if self.db is not None:
                self.db.close()
                self.db = None


async def main(check: bool) -> int:
    try:
        config = load_config(check)
        async with DiscordBot(config) as bot:
            if check:
                await bot.prepare_extensions()
                for command in bot.tree.get_commands():
                    command.to_dict(bot.tree)
                paths = [f"/{command.qualified_name}" for command in bot.tree.walk_commands()
                         if isinstance(command, app_commands.Command)]
                print("Sprawdzono konfigurację, migracje i komendy.")
                print("\n".join(paths))
            else:
                await bot.start(config.token)
        return 0
    except ConfigError as error:
        LOG.error("%s", error)
    except discord.LoginFailure:
        LOG.error("Discord odrzucił token. Ustaw token z karty Bot w Discord Developer Portal.")
    except discord.PrivilegedIntentsRequired:
        LOG.error("Sprawdź Message Content Intent i Server Members Intent w Developer Portal oraz odpowiadające im ustawienia DISCORD_MESSAGE_CONTENT i DISCORD_MEMBERS_INTENT.")
    except discord.Forbidden:
        LOG.error("Discord odmówił dostępu. Sprawdź instalację aplikacji i identyfikator serwera testowego.")
    except Exception as error:
        log_error(LOG, "Nie udało się uruchomić bota", getattr(error, "original", error))
    return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Sprawdź konfigurację i komendy lokalnie.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        raise SystemExit(asyncio.run(main(args.check)))
    except KeyboardInterrupt:
        pass
