import discord
from discord import app_commands


ACCENT = 0x5865F2
SUCCESS = 0x2FBF87
WARNING = 0xF5B942
DANGER = 0xE35D6A
MUTED = 0x7B879D
GIVEAWAY = 0xA970FF
ECONOMY = 0xF5B942
CASES = 0xA970FF
TICKET = 0x4EA3FF


def command_ref(bot, root: str, leaf: str | None = None) -> str:
    if leaf is None:
        return f"`/{root}`"
    group = bot.tree.get_command(root)
    if isinstance(group, app_commands.Group):
        for command in group.walk_commands():
            if isinstance(command, app_commands.Command) and (command.name == leaf or command.qualified_name == f"{root} {leaf}"):
                return f"`/{command.qualified_name}`"
    return f"`/{root} {leaf}`"


def command_refs(bot, root: str, *leaves: str) -> str:
    return " · ".join(command_ref(bot, root, leaf) for leaf in leaves)
