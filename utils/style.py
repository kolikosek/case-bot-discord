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

SECTIONS = {
    "Administracja": ACCENT,
    "Pomoc": ACCENT,
    "Ekonomia": ECONOMY,
    "Pożyczki": 0x3D9F8F,
    "Sklep": 0x3D9F8F,
    "Skrzynki": CASES,
    "Plecak": CASES,
    "Bitwy": 0xA970FF,
    "Warsztat": 0x9670DF,
    "Kasyno": 0xA970FF,
    "Napady": 0xDC8845,
    "Muzyka": 0x5988EF,
    "Giveawaye": GIVEAWAY,
    "Tickety": TICKET,
    "Kanały głosowe": 0x3BA5BD,
    "Weryfikacja": 0x3BA5BD,
    "Przewodnik": 0x3BA5BD,
    "Mój serwer": ACCENT,
    "Szukam ekipy": 0x3BA5BD,
    "Wydarzenia": 0x5979DB,
    "Turnieje": 0xCD9C3D,
    "Veto map": 0xCD9C3D,
    "Pomysły": 0x9670DF,
    "Ogłoszenia": 0x5979DB,
    "Oceny": 0x5979DB,
    "Logi serwera": MUTED,
}


def label_card(embed: discord.Embed, section: str) -> discord.Embed:
    embed.set_author(name=f"CASE BOT  •  {section}")
    return embed


def card(section: str, *, colour: int | discord.Colour | None = None, **kwargs) -> discord.Embed:
    accent = SECTIONS[section] if colour in (None, ACCENT) else colour
    return label_card(discord.Embed(colour=accent, **kwargs), section)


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
