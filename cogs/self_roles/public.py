from __future__ import annotations

import logging

import discord

from utility.interaction_safety import (
    safe_defer_interaction,
    safe_send_interaction_message,
)
from utility.role_menu import notice, role_select_placeholder

from .panels import PanelError, changes, check_role, heading

log = logging.getLogger(__name__)


def reserved_roles(db, guild: discord.Guild) -> set[int]:
    doc = db.guild_cache.get(guild.id, {})
    slots = (doc.get("color_roles") or {}).get("slots") or {}
    tickets = (doc.get("tickets") or {}).get("roles") or {}
    approval = (doc.get("forms") or {}).get("approval") or {}
    ids = [
        approval.get("role_id"), doc.get("gincana_staff_role_id"), doc.get("anti_mzk_staff_role_id"),
        doc.get("ignored_tts_role_id"), *((doc.get("tts_access") or {}).get("ignored_ids") or []),
        *tickets.values(),
        *(slot.get("role_id") for slot in slots.values()),
    ]
    reserved = {int(value) for value in ids if str(value).isdigit()}
    # Um cargo sem permissões globais ainda pode abrir canais privados.
    for channel in guild.channels:
        reserved.update(target.id for target in channel.overwrites)
    return reserved


def menu_id(guild_id: int, post: dict) -> str:
    return f"roles:pick:{guild_id}:{post['panel']['id']}:{post['version']}"


class RoleMenu(discord.ui.Select):
    def __init__(self, cog, guild_id: int, post: dict):
        panel = post["panel"]
        self.cog = cog
        self.guild_id = guild_id
        self.key = panel["id"]
        self.version = post["version"]
        options = [discord.SelectOption(label=o["label"], value=o["role_id"]) for o in panel["options"]]
        super().__init__(
            placeholder=role_select_placeholder(panel["title"]),
            custom_id=menu_id(guild_id, post),
            options=options,
            max_values=len(options) if panel["multiple"] else 1,
        )

    def current_panel(self, interaction: discord.Interaction) -> dict:
        if interaction.guild_id != self.guild_id or not isinstance(interaction.user, discord.Member):
            raise PanelError("Menu indisponível")
        posts = self.cog.db.get_self_roles_config(self.guild_id).get("posts", {})
        post = posts.get(self.key)
        if (not post or post["version"] != self.version or not interaction.message
                or post["message_id"] != interaction.message.id
                or post["panel"]["channel_id"] != str(interaction.channel_id)):
            raise PanelError("Este menu foi atualizado")
        return post["panel"]

    async def apply(self, interaction, values: list[str], *, refresh_member=False) -> str:
        panel = self.current_panel(interaction)
        guild = interaction.guild
        member = await guild.fetch_member(interaction.user.id) if refresh_member else interaction.user
        reserved = reserved_roles(self.cog.db, guild)
        add, remove = changes(panel, values, {role.id for role in member.roles})
        roles = {}
        for rid in add | remove:
            role = guild.get_role(rid)
            check_role(guild, role, reserved)
            roles[rid] = role

        # Não substitua a lista completa de cargos. Outra categoria pode mudar em paralelo.
        added, removed = [], []
        try:
            for rid in sorted(add):
                await member.add_roles(roles[rid], reason="Registro pelo menu de cargos")
                added.append(roles[rid])
            for rid in sorted(remove):
                await member.remove_roles(roles[rid], reason="Registro pelo menu de cargos")
                removed.append(roles[rid])
        except discord.HTTPException:
            try:
                for role in removed:
                    await member.add_roles(role, reason="Desfazendo atualização incompleta")
                for role in added:
                    await member.remove_roles(role, reason="Desfazendo atualização incompleta")
            except discord.HTTPException:
                log.exception("Falha ao desfazer alteração de cargos no servidor %s", guild.id)
            raise

        labels = {int(o["role_id"]): o["label"] for o in panel["options"]}
        lines = []
        for prefix, changed in (("＋", add), ("−", remove)):
            if changed:
                names = ", ".join(name for rid, name in labels.items() if rid in changed)
                lines.append(f"{prefix} {discord.utils.escape_markdown(names)}")
        result = "\n".join(lines)
        return result if 0 < len(result) <= 1900 else "Cargos atualizados"

    async def callback(self, interaction: discord.Interaction):
        values = list(self.values)
        if not await safe_defer_interaction(interaction, ephemeral=True, thinking=True, log=log):
            return
        try:
            lock = self.cog.member_lock(self.guild_id, interaction.user.id)
            # Uma segunda escolha pode ter chegado antes de a primeira trocar os cargos.
            queued = lock.locked()
            async with lock:
                result = await self.apply(interaction, values, refresh_member=queued)
        except PanelError as exc:
            result = str(exc)
        except discord.HTTPException:
            result = "Não consegui atualizar seus cargos agora"
        await safe_send_interaction_message(interaction, ephemeral=True, log=log, **notice(result))


class RoleCard(discord.ui.LayoutView):
    def __init__(self, cog, gid: int, post: dict):
        super().__init__(timeout=None)
        self.menu = RoleMenu(cog, gid, post)
        title = discord.utils.escape_markdown(heading(post["panel"]))
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(f"**{title}**"),
            discord.ui.ActionRow(self.menu),
        ))


def public_message(cog, gid: int, post: dict, *, editing=False) -> dict:
    payload = {"view": RoleCard(cog, gid, post), "allowed_mentions": discord.AllowedMentions.none()}
    if editing:
        # Limpa o texto ou o embed anterior ao converter uma publicação para V2.
        payload.update(content=None, embeds=[])
    return payload
