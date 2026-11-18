"""Administrator controls for the server's tournament defaults."""

import discord

from utils.common import SafeModal, SafeView, UserError, admin


class TournamentDefaultsView(SafeView):
    def __init__(self, cog, interaction):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = interaction.guild_id
        self.owner_id = interaction.user.id

    def check_access(self, interaction):
        if interaction.guild_id != self.guild_id or interaction.user.id != self.owner_id or not admin(interaction):
            raise UserError("Otwórz własny panel ustawień jako administrator tego serwera.")

    async def interaction_check(self, interaction):
        self.check_access(interaction)
        return await super().interaction_check(interaction)

    def render(self):
        return self.cog.render_defaults(self.guild_id)

    async def update(self, interaction, content):
        await interaction.edit_original_response(content=content, embed=self.render(), view=self,
                                                 allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.select(placeholder="Wybierz kategorię pokoi głosowych", cls=discord.ui.ChannelSelect,
                       channel_types=[discord.ChannelType.category], row=0)
    async def category(self, interaction, select):
        self.cog.set_default_category(interaction, select.values[0].id)
        await interaction.response.edit_message(content="✅ Zapisano kategorię pokoi głosowych.",
                                                embed=self.render(), view=self,
                                                allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="Edytuj pulę map", style=discord.ButtonStyle.primary, row=1)
    async def maps(self, interaction, button):
        await interaction.response.send_modal(DefaultMapPool(self))

    @discord.ui.button(label="Przywróć pulę map", row=1)
    async def reset_maps(self, interaction, button):
        await interaction.response.defer()
        self.cog.set_default_maps(interaction, None)
        await self.update(interaction, "✅ Przywrócono domyślną pulę map.")

    @discord.ui.button(label="Przywróć kategorię", row=1)
    async def reset_category(self, interaction, button):
        self.cog.set_default_category(interaction, None)
        await interaction.response.edit_message(content="✅ Przywrócono domyślny wybór kategorii.",
                                                embed=self.render(), view=self,
                                                allowed_mentions=discord.AllowedMentions.none())


class DefaultMapPool(SafeModal, title="Domyślna pula map"):
    def __init__(self, view):
        super().__init__(timeout=180)
        self.view = view
        self.maps = discord.ui.TextInput(label="Nazwy map oddzielone przecinkami",
                                         default=", ".join(view.cog.store.maps(view.guild_id)),
                                         style=discord.TextStyle.paragraph, max_length=640)
        self.add_item(self.maps)

    async def on_submit(self, interaction):
        self.view.check_access(interaction)
        maps = self.maps.value.strip()
        if not maps:
            raise UserError("Wpisz nazwy map oddzielone przecinkami.")
        await interaction.response.defer()
        self.view.cog.set_default_maps(interaction, maps)
        await self.view.update(interaction, "✅ Zapisano domyślną pulę map.")
