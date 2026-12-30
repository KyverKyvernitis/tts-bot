from __future__ import annotations

import logging
import textwrap
from copy import deepcopy
from uuid import uuid4

import discord

from .names import name_key
from .panels import (
    MAX_MESSAGE,
    MAX_PANELS,
    PanelError,
    caption,
    check_role,
    editable_options,
    heading,
    panels_from,
)
from .public import reserved_roles
from .publish import prepare, publish, withdraw

log = logging.getLogger(__name__)
NO_MENTIONS = discord.AllowedMentions.none()


async def notify(interaction, text):
    send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    await send(text, ephemeral=True, allowed_mentions=NO_MENTIONS)


class PanelModal(discord.ui.Modal):
    def __init__(self, editor, new):
        super().__init__(title="Nova mensagem" if new else "Editar mensagem")
        self.editor = editor
        self.panel = {"id": uuid4().hex[:16], "options": [], "multiple": True} if new else deepcopy(editor.panel)
        self.previous = deepcopy(editor.state)
        self.new = new
        self.title_input = discord.ui.TextInput(label="Nome da categoria", default=self.panel.get("title"), max_length=75)
        self.message_input = discord.ui.TextInput(
            label="Mensagem acima do menu", default=self.panel.get("message"),
            placeholder="Em branco, usa o nome da categoria", required=False, max_length=MAX_MESSAGE,
        )
        self.emoji = discord.ui.TextInput(label="Emoji", default=self.panel.get("emoji"), required=False, max_length=24)
        lines = [o["label"] + (" | " + o["role_id"] if o["role_id"] else "") for o in self.panel["options"]]
        self.options = discord.ui.TextInput(
            label="Opções · uma por linha · nome ou nome | ID",
            style=discord.TextStyle.paragraph, default="\n".join(lines), max_length=4000,
        )
        for item in (self.title_input, self.emoji, self.message_input, self.options):
            self.add_item(item)

    async def on_submit(self, interaction):
        if not await self.editor.interaction_check(interaction):
            return
        if self.previous != self.editor.state:
            return await notify(interaction, "A configuração mudou. Abra a edição novamente")
        try:
            self.panel.update(
                title=self.title_input.value, emoji=self.emoji.value, message=self.message_input.value,
                options=editable_options(self.options.value, self.panel["options"]),
            )
            panels = deepcopy(self.previous["panels"])
            if self.new:
                panels.append(self.panel)
            else:
                panels = [self.panel if p["id"] == self.panel["id"] else p for p in panels]
            await self.editor.save(interaction, panels, self.panel["id"])
        except PanelError as exc:
            await notify(interaction, str(exc))


class Confirm(discord.ui.View):
    def __init__(self, editor, action, state, chosen, text):
        super().__init__(timeout=120)
        self.editor = editor
        self.before = deepcopy(editor.state)
        self.state = state
        self.action = action
        self.key = editor.panel["id"]
        self.chosen = chosen
        self.pages = [text] if len(text) <= 2000 else textwrap.wrap(text, width=1850, replace_whitespace=False)
        self.page = 0
        if len(self.pages) == 1:
            self.remove_item(self.previous)
            self.remove_item(self.next_page)
        else:
            self.confirm.disabled = True

    @property
    def content(self):
        if len(self.pages) == 1:
            return self.pages[0]
        return f"{self.page + 1}/{len(self.pages)}\n{self.pages[self.page]}"

    async def turn(self, interaction, delta):
        self.page = max(0, min(len(self.pages) - 1, self.page + delta))
        self.previous.disabled = self.page == 0
        self.next_page.disabled = self.page == len(self.pages) - 1
        self.confirm.disabled = not self.next_page.disabled
        await interaction.response.edit_message(content=self.content, view=self, allowed_mentions=NO_MENTIONS)

    @discord.ui.button(label="Anterior", disabled=True)
    async def previous(self, interaction, button):
        await self.turn(interaction, -1)

    @discord.ui.button(label="Próxima")
    async def next_page(self, interaction, button):
        await self.turn(interaction, 1)

    async def interaction_check(self, interaction):
        return await self.editor.interaction_check(interaction)

    @discord.ui.button(label="Confirmar", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        await interaction.response.defer()
        self.stop()
        editor = self.editor
        guild = interaction.guild
        async with editor.cog.member_lock(guild.id, 0):
            try:
                await editor.cog.db.reload_guild_cache(guild.id)
                if self.before != editor.cog.config(guild.id):
                    raise PanelError("A configuração mudou. Confira antes de publicar")
                if self.action in ("publish", "all"):
                    await publish(editor.cog, guild, self.state, self.chosen, self.action == "all")
                    result = "Registro atualizado"
                else:
                    if self.key in self.state["posts"]:
                        await withdraw(editor.cog, guild, self.state, self.key)
                    if self.action == "delete":
                        self.state["panels"] = [p for p in self.state["panels"] if p["id"] != self.key]
                        await editor.cog.save(guild.id, self.state)
                    result = "Mensagem retirada" if self.action == "withdraw" else "Categoria excluída"
            except PanelError as exc:
                result = str(exc)
            except discord.HTTPException:
                log.exception("Erro ao publicar registro do servidor %s", guild.id)
                result = "Não consegui concluir. Confira minhas permissões e os canais"
            editor.reload()
        await interaction.edit_original_response(content=result, view=None, allowed_mentions=NO_MENTIONS)
        await editor.message.edit(**editor.payload())

    @discord.ui.button(label="Cancelar")
    async def cancel(self, interaction, button):
        self.stop()
        await interaction.response.edit_message(content="Cancelado", view=None)


class Editor(discord.ui.View):
    def __init__(self, cog, ctx):
        super().__init__(timeout=600)
        self.cog = cog
        self.ctx = ctx
        self.key = None
        self.message = None
        self.reload()

    def reload(self):
        self.state = self.cog.config(self.ctx.guild.id)
        panels = self.state["panels"]
        if self.key not in {p["id"] for p in panels}:
            self.key = panels[0]["id"]

    @property
    def panel(self):
        return next(p for p in self.state["panels"] if p["id"] == self.key)

    async def interaction_check(self, interaction):
        if (interaction.guild_id == self.ctx.guild.id and interaction.user.id == self.ctx.author.id
                and interaction.user.guild_permissions.administrator and not self.is_finished()):
            return True
        await notify(interaction, "Abra seu próprio editor com o comando de cargos")
        return False

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.delete()
            except discord.HTTPException:
                pass

    def payload(self):
        panels, panel = self.state["panels"], self.panel
        self.categories.options = [
            discord.SelectOption(label=caption(p), value=p["id"], default=p["id"] == self.key) for p in panels
        ]
        self.up.disabled = self.key == panels[0]["id"]
        self.down.disabled = self.key == panels[-1]["id"]
        self.new.disabled = len(panels) >= MAX_PANELS
        self.mode.label = "Múltipla" if panel["multiple"] else "Única"
        self.actions.options = [
            discord.SelectOption(label="Publicar esta mensagem", value="publish"),
            discord.SelectOption(label="Publicar todas em ordem", value="all"),
            discord.SelectOption(label="Editar cores", value="colors"),
        ]
        if self.key in self.state["posts"]:
            self.actions.add_option(label="Retirar do canal", value="withdraw")
        if len(panels) > 1:
            self.actions.add_option(label="Excluir categoria", value="delete")
        self.actions.add_option(label="Fechar editor", value="close")
        channel = panel["channel_id"] or str(self.ctx.channel.id)
        labels = " · ".join(o["label"] for o in panel["options"])
        status = "Publicada" if self.state["posts"].get(self.key, {}).get("panel") == panel else "Rascunho"
        content = f"**{caption(panel)}** · <#{channel}> · {status}\n"
        if panel["message"]:
            content += panel["message"] + "\n"
        content += labels[:1600]
        return {"content": content, "view": self, "allowed_mentions": NO_MENTIONS}

    async def save(self, interaction, panels, key=None):
        panels = panels_from(panels)
        before = self.state
        await interaction.response.defer()
        gid = self.ctx.guild.id
        async with self.cog.member_lock(gid, 0):
            await self.cog.db.reload_guild_cache(gid)
            if before != self.cog.config(gid):
                self.reload()
                await notify(interaction, "A configuração mudou. Confira e tente de novo")
            else:
                updated = {**self.state, "panels": panels}
                await self.cog.save(gid, updated)
                self.state = updated
                self.key = key or self.key
        await self.message.edit(**self.payload())

    @discord.ui.select(placeholder="Mensagem", row=0)
    async def categories(self, interaction, select):
        self.key = select.values[0]
        await interaction.response.edit_message(**self.payload())

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Canal desta mensagem",
                       channel_types=[discord.ChannelType.text, discord.ChannelType.news], row=1)
    async def channel(self, interaction, select):
        panels = deepcopy(self.state["panels"])
        panels[panels.index(self.panel)]["channel_id"] = str(select.values[0].id)
        await self.save(interaction, panels)

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Vincular cargos existentes", max_values=25, row=2)
    async def roles(self, interaction, select):
        panels = deepcopy(self.state["panels"])
        options = panels[panels.index(self.panel)]["options"]
        try:
            reserved = reserved_roles(self.cog.db, interaction.guild)
            for role in select.values:
                check_role(interaction.guild, role, reserved)
                if any(item["role_id"] == str(role.id) for item in options):
                    continue
                match = next((o for o in options if name_key(o["label"]) == name_key(role.name)), None)
                if match:
                    match.update(role_id=str(role.id), label=role.name)
                else:
                    options.append({"label": role.name, "role_id": str(role.id)})
            await self.save(interaction, panels)
        except PanelError as exc:
            await notify(interaction, str(exc))

    @discord.ui.button(label="Editar", style=discord.ButtonStyle.primary, row=3)
    async def edit(self, interaction, button):
        await interaction.response.send_modal(PanelModal(self, False))

    @discord.ui.button(label="Múltipla", row=3)
    async def mode(self, interaction, button):
        panels = deepcopy(self.state["panels"])
        panels[panels.index(self.panel)]["multiple"] = not self.panel["multiple"]
        await self.save(interaction, panels)

    async def move(self, interaction, direction):
        panels = list(self.state["panels"])
        index = panels.index(self.panel)
        target = max(0, min(index + direction, len(panels) - 1))
        panels.insert(target, panels.pop(index))
        await self.save(interaction, panels)

    @discord.ui.button(label="↑", row=3)
    async def up(self, interaction, button):
        await self.move(interaction, -1)

    @discord.ui.button(label="↓", row=3)
    async def down(self, interaction, button):
        await self.move(interaction, 1)

    @discord.ui.button(label="Nova", row=3)
    async def new(self, interaction, button):
        await interaction.response.send_modal(PanelModal(self, True))

    @discord.ui.select(placeholder="Publicar e mais opções", row=4)
    async def actions(self, interaction, select):
        action = select.values[0]
        if action == "close":
            self.stop()
            await interaction.response.defer()
            await self.on_timeout()
            return
        if action == "colors":
            command = self.cog.bot.get_command("coloredit")
            if command is None:
                return await notify(interaction, "Editor de cores indisponível")
            await interaction.response.defer()
            await self.ctx.invoke(command)
            return

        state = deepcopy(self.state)
        chosen = []
        if action in ("publish", "all"):
            try:
                chosen = prepare(self.cog, interaction.guild, state, self.key if action == "publish" else None, self.ctx.channel.id)
            except PanelError as exc:
                return await notify(interaction, str(exc))
            lines = []
            for panel in chosen:
                items = [
                    f"<@&{o['role_id']}>" if o["role_id"] else f"+ {o['label']}"
                    for o in panel["options"]
                ]
                lines.append(f"**{heading(panel)}** · <#{panel['channel_id']}>\n" + ", ".join(items))
            if action == "all":
                obsolete = set(state["posts"]) - {p["id"] for p in chosen}
                if obsolete:
                    lines.append(f"Retirar {len(obsolete)} mensagem(ns) sem categoria")
            missing = any(not o["role_id"] for p in chosen for o in p["options"])
            prompt = "Publicar? Os cargos com + serão criados" if missing else "Publicar?"
            text = "\n\n".join([prompt, *lines])
        elif action == "withdraw" and self.key in state["posts"]:
            text = f"Retirar {caption(self.panel)} do canal?"
        elif action == "delete" and len(state["panels"]) > 1:
            text = f"Excluir {caption(self.panel)} e retirar a mensagem do canal?"
        else:
            return await notify(interaction, "Ação indisponível")
        confirmation = Confirm(self, action, state, chosen, text)
        await interaction.response.send_message(
            confirmation.content, view=confirmation, ephemeral=True, allowed_mentions=NO_MENTIONS,
        )
