import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


PROJECT = Path(__file__).resolve().parents[1]


class ConfigError(ValueError):
    pass


def flag(name: str, default: bool) -> bool:
    value = os.getenv(name, "").strip().lower()
    if not value:
        return default
    if value not in {"true", "false"}:
        raise ConfigError(f"{name} przyjmuje true albo false.")
    return value == "true"


@dataclass(frozen=True)
class Config:
    token: str
    guild_id: int | None
    db_path: str
    message_content: bool
    sync_commands: bool
    members_intent: bool = False


def load_config(check: bool = False) -> Config:
    load_dotenv(PROJECT / ".env")
    token = next((value.strip() for name in ("DEBUG_TOKEN", "TOKEN", "DISCORD_TOKEN")
                  if (value := os.getenv(name, "")).strip()), "")
    if not check and not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", token):
        raise ConfigError("Wpisz prawdziwy token Discorda do TOKEN w pliku .env lub panelu hostingu.")
    guild = os.getenv("DISCORD_GUILD_ID", "").strip()
    if guild and not re.fullmatch(r"[0-9]{17,20}", guild):
        raise ConfigError("DISCORD_GUILD_ID musi być identyfikatorem serwera Discord.")
    path = os.getenv("BOT_DB_PATH", "").strip() or "./data/bot.sqlite3"
    return Config(
        token=token,
        guild_id=int(guild) if guild else None,
        db_path=":memory:" if check or path == ":memory:" else str((PROJECT / path).resolve()),
        message_content=flag("DISCORD_MESSAGE_CONTENT", True),
        sync_commands=flag("DISCORD_SYNC_COMMANDS", True),
        members_intent=flag("DISCORD_MEMBERS_INTENT", False),
    )


def open_database(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=WAL")
    except BaseException:
        db.close()
        raise
    return db
