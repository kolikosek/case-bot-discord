"""Owner controls displayed directly in a temporary voice channel's chat."""
import discord

from utils.common import SafeModal, SafeView, UserError, defer, reply
from utils.style import ACCENT, DANGER, SUCCESS, card


NO_MENTIONS = discord.AllowedMentions.none()
USER_ACTIONS = {
    "allow": ("➕ Zaproś osobę", "Wybierz osobę, która ma widzieć kanał i móc do niego dołączyć.", "✅ Nadano dostęp do kanału."),
    "block": ("🚫 Zablokuj osobę", "Wybierz osobę, która ma stracić dostęp. Jeśli jest na kanale, zostanie rozłączona.", "🚫 Zablokowano dostęp do kanału."),
    "unblock": ("✅ Odblokuj osobę", "Wybierz osobę, której blokadę chcesz usunąć.", "✅ Usunięto indywidualną blokadę."),
    "kick": ("👢 Rozłącz osobę", "Wybierz uczestnika tego kanału. Samo rozłączenie nie blokuje powrotu.", "👢 Rozłączono osobę z kanału."),
    "transfer": ("👑 Przekaż kanał", "Wybierz człowieka, który jest teraz na tym kanale i ma zostać nowym właścicielem.", "👑 Przekazano zarządzanie kanałem."),
}


def room_embed(channel, room):
    name = discord.utils.escape_mentions(discord.utils.escape_markdown(channel.name))
    embed = card("Kanały głosowe", title="🏠 Twój kanał głosowy", description=(
        f"**{name}**\n"
        "Zarządzaj kanałem z tego czatu. Przyciski obsługuje właściciel lub administrator."
    ), colour=ACCENT)
    embed.add_field(name="👑 Właściciel", value=f"<@{room['owner_id']}>")
    embed.add_field(name="👥 Uczestnicy", value=f"{len(channel.members)} / {room['user_limit'] or 'bez limitu'}")
    embed.add_field(name="🔐 Dołączanie", value="🔒 Tylko zaproszeni" if room["locked"] else "🔓 Zgodnie z dostępem kategorii")
    embed.add_field(name="👁️ Widoczność", value="🙈 Ukryty przed pozostałymi" if room["hidden"] else "👀 Zgodnie z dostępem kategorii")
    access = tuple(room.get("access", {}).values())
    embed.add_field(name="📋 Wyjątki dostępu", value=f"{access.count('allow')} zaproszeń · {access.count('block')} blokad")
    embed.add_field(name="📌 Warto wiedzieć", value=(
        "Zaproszone osoby mogą wejść również po zamknięciu kanału. Administratorzy zachowują swoje uprawnienia. "
        "Pusty kanał zostanie usunięty automatycznie."
    ), inline=False)
    embed.set_footer(text=f"Panel zapisany • tempvoice:{channel.id}")
    return embed


class RoomReferences:
    def __init__(self, cog, room, actor_id):
        self.cog = cog
        self.guild_id = room["guild_id"]
        self.channel_id = room["channel_id"]
        self.panel_id = room["panel_id"]
        self.actor_id = actor_id

    def context(self, interaction):
        if interaction.guild_id != self.guild_id or interaction.user.id != self.actor_id:
            raise UserError("Ten formularz należy do innej osoby lub innego serwera.")
        return self.cog.service.context(interaction, channel_id=self.channel_id, panel_id=self.panel_id)

    async def action(self, interaction, action, value=None):
        self.context(interaction)
        return await self.cog.service.action(interaction, action, value,
                                             channel_id=self.channel_id, panel_id=self.panel_id)


class RoomModal(SafeModal):
    def __init__(self, cog, room, actor_id, action):
        self.refs = RoomReferences(cog, room, actor_id)
        self.action = action
        title = "✏️ Nazwa kanału" if action == "rename" else "👥 Limit uczestników"
        super().__init__(title=title, timeout=180)
        self.value = discord.ui.TextInput(
            label="Nowa nazwa" if action == "rename" else "Liczba osób od 0 do 99",
            default=room["name"][:100] if action == "rename" else str(room["user_limit"]),
            placeholder="Wpisz nazwę kanału" if action == "rename" else "0 oznacza brak limitu",
            min_length=1, max_length=100 if action == "rename" else 2,
        )
        self.add_item(self.value)

    async def on_submit(self, interaction):
        self.refs.context(interaction)
        value = self.value.value.strip()
        if self.action == "limit":
            if not value.isascii() or not value.isdecimal() or not 0 <= int(value) <= 99:
                raise UserError("Wpisz liczbę od 0 do 99. Zero oznacza brak limitu.")
            value = int(value)
        await defer(interaction)
        await self.refs.action(interaction, self.action, value)
        await reply(interaction, "✅ Zmieniono nazwę kanału." if self.action == "rename" else "✅ Zapisano limit uczestników.")


class RoomUserSelect(discord.ui.UserSelect):
    def __init__(self):
        super().__init__(placeholder="Wybierz jedną osobę", min_values=1, max_values=1)

    async def callback(self, interaction):
        view = self.view
        view.refs.context(interaction)
        if view.used:
            raise UserError("Ten wybór został już wykorzystany. Otwórz nowy z panelu kanału.")
        view.used = True
        await defer(interaction)
        try:
            await view.refs.action(interaction, view.action, self.values[0])
        except Exception:
            view.used = False
            raise
        await reply(interaction, USER_ACTIONS[view.action][2], view=None)
        view.stop()


class RoomUserView(SafeView):
    def __init__(self, cog, room, actor_id, action):
        super().__init__(timeout=120)
        self.refs = RoomReferences(cog, room, actor_id)
        self.action = action
        self.used = False
        self.add_item(RoomUserSelect())

    async def interaction_check(self, interaction):
        if not await super().interaction_check(interaction):
            return False
        self.refs.context(interaction)
        return True


class DeleteRoomView(SafeView):
    def __init__(self, cog, room, actor_id):
        super().__init__(timeout=60)
        self.refs = RoomReferences(cog, room, actor_id)
        self.used = False

    async def interaction_check(self, interaction):
        if not await super().interaction_check(interaction):
            return False
        self.refs.context(interaction)
        return True

    @discord.ui.button(label="Usuń kanał i jego czat", emoji="🗑️", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        self.refs.context(interaction)
        if self.used:
            raise UserError("To potwierdzenie zostało już wykorzystane.")
        self.used = True
        await interaction.response.edit_message(content="🗑️ Usuwam kanał. Jego uczestnicy zostaną rozłączeni.", embed=None, view=None)
        await self.refs.action(interaction, "delete")
        self.stop()

    @discord.ui.button(label="Zachowaj kanał", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.refs.context(interaction)
        if self.used:
            raise UserError("To potwierdzenie zostało już wykorzystane.")
        self.used = True
        await interaction.response.edit_message(content="🏠 Kanał pozostaje aktywny.", embed=None, view=None)
        self.stop()


class RoomPanel(SafeView):
    def __init__(self, cog, room=None):
        super().__init__(timeout=None)
        self.cog = cog
        if room:
            self.lock.disabled = bool(room["locked"])
            self.unlock.disabled = not bool(room["locked"])
            self.hide.disabled = bool(room["hidden"])
            self.show.disabled = not bool(room["hidden"])

    async def interaction_check(self, interaction):
        if not await super().interaction_check(interaction):
            return False
        self.cog.service.context(interaction)
        return True

    async def run_action(self, interaction, action, value=None, message="✅ Zapisano ustawienia kanału."):
        self.cog.service.context(interaction)
        await defer(interaction)
        await self.cog.service.action(interaction, action, value)
        await reply(interaction, message)

    async def choose_user(self, interaction, action):
        room, _ = self.cog.service.context(interaction)
        title, text, _ = USER_ACTIONS[action]
        await reply(interaction, embed=card("Kanały głosowe", title=title, description=text, colour=ACCENT),
                    view=RoomUserView(self.cog, room, interaction.user.id, action))

    @discord.ui.button(label="Nazwa", emoji="✏️", style=discord.ButtonStyle.secondary, custom_id="tempvoice:rename", row=0)
    async def rename(self, interaction, button):
        room, _ = self.cog.service.context(interaction)
        await interaction.response.send_modal(RoomModal(self.cog, room, interaction.user.id, "rename"))

    @discord.ui.button(label="Limit osób", emoji="👥", style=discord.ButtonStyle.secondary, custom_id="tempvoice:limit", row=0)
    async def limit(self, interaction, button):
        room, _ = self.cog.service.context(interaction)
        await interaction.response.send_modal(RoomModal(self.cog, room, interaction.user.id, "limit"))

    @discord.ui.button(label="Zamknij", emoji="🔒", style=discord.ButtonStyle.primary, custom_id="tempvoice:lock", row=0)
    async def lock(self, interaction, button):
        await self.run_action(interaction, "set_lock", True, "🔒 Kanał jest dostępny tylko dla właściciela i zaproszonych osób.")

    @discord.ui.button(label="Otwórz", emoji="🔓", style=discord.ButtonStyle.secondary, custom_id="tempvoice:unlock", row=0)
    async def unlock(self, interaction, button):
        await self.run_action(interaction, "set_lock", False, "🔓 Przywrócono dostęp zgodny z kategorią. Indywidualne blokady nadal obowiązują.")

    @discord.ui.button(label="Ukryj", emoji="🙈", style=discord.ButtonStyle.secondary, custom_id="tempvoice:hide", row=1)
    async def hide(self, interaction, button):
        await self.run_action(interaction, "set_hidden", True, "🙈 Ukryto kanał przed pozostałymi osobami.")

    @discord.ui.button(label="Pokaż", emoji="👀", style=discord.ButtonStyle.secondary, custom_id="tempvoice:show", row=1)
    async def show(self, interaction, button):
        await self.run_action(interaction, "set_hidden", False, "👀 Przywrócono widoczność zgodną z kategorią.")

    @discord.ui.button(label="Zaproś", emoji="➕", style=discord.ButtonStyle.success, custom_id="tempvoice:allow", row=1)
    async def allow(self, interaction, button):
        await self.choose_user(interaction, "allow")

    @discord.ui.button(label="Zablokuj osobę", emoji="🚫", style=discord.ButtonStyle.secondary, custom_id="tempvoice:block", row=1)
    async def block(self, interaction, button):
        await self.choose_user(interaction, "block")

    @discord.ui.button(label="Odblokuj osobę", emoji="✅", style=discord.ButtonStyle.secondary, custom_id="tempvoice:unblock", row=2)
    async def unblock(self, interaction, button):
        await self.choose_user(interaction, "unblock")

    @discord.ui.button(label="Rozłącz", emoji="👢", style=discord.ButtonStyle.secondary, custom_id="tempvoice:kick", row=2)
    async def kick(self, interaction, button):
        await self.choose_user(interaction, "kick")

    @discord.ui.button(label="Przekaż", emoji="👑", style=discord.ButtonStyle.secondary, custom_id="tempvoice:transfer", row=2)
    async def transfer(self, interaction, button):
        await self.choose_user(interaction, "transfer")

    @discord.ui.button(label="Odśwież", emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="tempvoice:refresh", row=2)
    async def refresh(self, interaction, button):
        await self.run_action(interaction, "refresh", message="🔄 Odświeżono panel kanału.")

    @discord.ui.button(label="Lista dostępu", emoji="📋", style=discord.ButtonStyle.secondary,
                       custom_id="tempvoice:access", row=3)
    async def access(self, interaction, button):
        room, _ = self.cog.service.context(interaction)
        embed = card("Kanały głosowe", title="📋 Dostęp do kanału", description="Osobiste zaproszenia i blokady dla tego pokoju.",
                              colour=ACCENT)
        for rule, title in (("allow", "✅ Zaproszeni"), ("block", "⛔ Zablokowani")):
            users = [f"<@{user_id}>" for user_id, value in room["access"].items() if value == rule]
            summary = ", ".join(users[:20]) or "Brak"
            if len(users) > 20:
                summary += f" i {len(users) - 20} kolejnych"
            embed.add_field(name=title, value=summary, inline=False)
        await reply(interaction, embed=embed)

    @discord.ui.button(label="Usuń kanał", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="tempvoice:delete", row=3)
    async def delete(self, interaction, button):
        room, _ = self.cog.service.context(interaction)
        embed = card("Kanały głosowe", title="🗑️ Usunąć kanał?", description=(
            "Kanał głosowy i jego czat zostaną usunięte. Wszyscy uczestnicy zostaną rozłączeni."
        ), colour=DANGER)
        await reply(interaction, embed=embed, view=DeleteRoomView(self.cog, room, interaction.user.id))
