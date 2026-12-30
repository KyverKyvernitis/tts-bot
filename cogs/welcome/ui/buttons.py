from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

import discord

from .modals_message import WelcomeEmbedTextModal, WelcomeMessageModal

if TYPE_CHECKING:
    from .panels import WelcomeAdminView


class _ToggleButton(discord.ui.Button):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        self.enable = not panel.config["enabled"]
        super().__init__(
            label="Ativar" if self.enable else "Pausar",
            style=discord.ButtonStyle.success if self.enable else discord.ButtonStyle.secondary,
        )

    async def callback(self, interaction: discord.Interaction):
        if self.enable and not self.panel.config["channel_id"]:
            self.panel.notice = "Escolha um canal antes de ativar."
        else:
            cfg = {**self.panel.config, "enabled": self.enable}
            saved = await self.panel.save_config(cfg, "")
            if saved and self.enable:
                asyncio.create_task(self.panel.cog._refresh_invite_cache_for_guild(interaction.guild))
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _ChannelButton(discord.ui.Button):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        super().__init__(label="Trocar canal", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        self.panel.notice = ""
        self.panel.go_to("channel")
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _EditTextButton(discord.ui.Button):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        super().__init__(label="Editar texto", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction):
        modal = WelcomeEmbedTextModal if self.panel.config["render_mode"] == "embed" else WelcomeMessageModal
        await interaction.response.send_modal(modal(self.panel))


class _BackButton(discord.ui.Button):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        super().__init__(label="Voltar", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        self.panel.go_back()
        self.panel._rebuild()
        await interaction.response.edit_message(view=self.panel)


class _CloseButton(discord.ui.Button):
    def __init__(self, panel: WelcomeAdminView):
        self.panel = panel
        super().__init__(label="Fechar", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        self.panel.stop()
        with contextlib.suppress(Exception):
            if not interaction.response.is_done():
                await interaction.response.defer()
        targets = [self.panel.message, self.panel.command_message]
        for message in targets:
            if message is None:
                continue
            with contextlib.suppress(discord.HTTPException, discord.NotFound, discord.Forbidden):
                await message.delete()


class _PreviewButton(discord.ui.Button):
    def __init__(self, panel: WelcomeAdminView, *, dm: bool = False, variant_id: str = ""):
        self.panel = panel
        self.dm = dm
        self.variant_id = variant_id
        super().__init__(label="Ver prévia", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        await self.panel.send_preview(interaction, dm=self.dm, variant_id=self.variant_id)


__all__ = [
    "_BackButton",
    "_ChannelButton",
    "_CloseButton",
    "_EditTextButton",
    "_PreviewButton",
    "_ToggleButton",
]
