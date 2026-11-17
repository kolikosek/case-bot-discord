import discord

from utils.common import SafeView, UserError, require_module
from utils.style import CASES, SUCCESS, card
from .case_catalog import RARITIES, WEAR_NAMES


def coins(value):
    return f"{int(value):,}".replace(",", " ") + " 🪙"


def safe(value, limit=100):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(value)[:limit]))


def rarity_data(key):
    return RARITIES.get(key, {"name": str(key), "emoji": "💠", "color": CASES})


def item_name(item):
    return ("StatTrak™ " if item.get("stattrak") else "") + item["name"]


def item_line(item, show_id=True):
    rarity = rarity_data(item["rarity"])
    marker = "🔒 " if item.get("locked") else ""
    identity = f"`#{item['id']}` " if show_id and item.get("id") else ""
    return f"{rarity['emoji']} {marker}{identity}**{safe(item_name(item), 65)}** · {coins(item['value'])}"


def item_embed(item, title=None):
    rarity = rarity_data(item["rarity"])
    embed = card("Plecak", title=title or f"{rarity['emoji']} {item_name(item)}", colour=rarity["color"])
    embed.description = f"**{safe(item_name(item), 150)}**\n{rarity['emoji']} {rarity['name']}"
    embed.add_field(name="🪙 Wartość sprzedaży", value=coins(item["value"]))
    wear = item.get("wear", "—")
    embed.add_field(name="🧤 Stan", value=f"{WEAR_NAMES.get(wear, wear)} · {wear}")
    embed.add_field(name="🆔 Numer skina", value=f"`#{item['id']}`")
    embed.add_field(name="🔬 Float", value=f"`{item.get('float_value', 0):.6f}`")
    embed.add_field(name="🎨 Pattern", value=f"`{item.get('pattern', 0)}`")
    embed.add_field(name="🔐 Blokada sprzedaży", value="🔒 Aktywna" if item.get("locked") else "🔓 Wyłączona")
    embed.set_footer(text="Wirtualny ekwipunek serwera • skiny i monety są częścią zabawy")
    return embed


def action_embed(section, title, text, colour=SUCCESS):
    return card(section, title=title, description=text, colour=colour)


class OwnedView(SafeView):
    def __init__(self, owner_id, *, module="cases", timeout=300, guild_id=None):
        super().__init__(timeout=timeout)
        self.owner_id = owner_id
        self.module = module
        self.guild_id = guild_id

    async def interaction_check(self, interaction):
        if not await super().interaction_check(interaction):
            return False
        if interaction.user.id != self.owner_id:
            raise UserError("Ten panel należy do innej osoby. Otwórz własny przez komendę.")
        if self.guild_id is not None and interaction.guild_id != self.guild_id:
            raise UserError("Ten panel należy do innego serwera.")
        require_module(interaction, self.module)
        return True
