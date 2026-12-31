from __future__ import annotations

from copy import deepcopy
from uuid import uuid4

import discord

from utility.role_menu import walk_components

from .names import RoleIndex, name_key
from .panels import PanelError, check_role, panels_from
from .public import LAYOUT_VERSION, menu_id, public_message, reserved_roles


def target_channel(guild, channel_id):
    channel = guild.get_channel(int(channel_id))
    if not isinstance(channel, discord.TextChannel):
        raise PanelError("Escolha um canal de texto disponível")
    permissions = channel.permissions_for(guild.me)
    if not (permissions.view_channel and permissions.send_messages and permissions.read_message_history):
        raise PanelError(f"Preciso ver, enviar e ler o histórico em #{channel.name}")
    return channel


def prepare(cog, guild, config, selected, fallback):
    """Resolve os vínculos para a prévia. Só o administrador confirma a criação."""
    chosen = [p for p in config["panels"] if selected is None or p["id"] == selected]
    if not chosen:
        raise PanelError("Mensagem indisponível")
    reserved = reserved_roles(cog.db, guild)
    for key, post in config.get("posts", {}).items():
        if selected and key != selected:
            reserved.update(int(o["role_id"]) for o in post["panel"]["options"])
    if not guild.me or not guild.me.guild_permissions.manage_roles:
        raise PanelError("Preciso da permissão Gerenciar cargos")
    index = RoleIndex(guild.roles)
    pending = set()
    for panel in chosen:
        if not panel["channel_id"]:
            panel["channel_id"] = str(fallback)
        target_channel(guild, panel["channel_id"])
        for option in panel["options"]:
            if option["role_id"]:
                role = guild.get_role(int(option["role_id"]))
            else:
                role = index.match(option["label"])
                if role is None:
                    name = name_key(option["label"])
                    if name in pending:
                        raise PanelError(f"Vincule os cargos com nomes iguais pelo ID: {option['label']}")
                    pending.add(name)
                    continue
                option["role_id"] = str(role.id)
            check_role(guild, role, reserved)
            option["label"] = role.name
    panels_from(config["panels"])
    return chosen


async def fetch_owned(cog, guild, post):
    channel_id = int(post["panel"]["channel_id"])
    try:
        # Uma ausência no cache não prova que o canal foi apagado.
        channel = guild.get_channel(channel_id) or await guild.fetch_channel(channel_id)
        message = await channel.fetch_message(post["message_id"])
    except discord.NotFound:
        return None
    if message.author.id != cog.bot.user.id:
        raise PanelError("Esta mensagem não é da Osaka")
    return message


async def fetch_menu(cog, guild, post):
    message = await fetch_owned(cog, guild, post)
    if message:
        expected = menu_id(guild.id, post)
        for child in walk_components(message.components):
            if isinstance(child, discord.SelectMenu) and child.custom_id == expected:
                return message, child
    raise PanelError("Mensagem ausente ou substituída")


async def withdraw(cog, guild, config, key):
    post = config["posts"][key]
    message = await fetch_owned(cog, guild, post)
    if message:
        await message.delete()
    del config["posts"][key]
    await cog.save(guild.id, config, field="posts")


async def publish(cog, guild, config, chosen, publish_all):
    posts = config.setdefault("posts", {})
    reserved = reserved_roles(cog.db, guild)
    for panel in chosen:
        target_channel(guild, panel["channel_id"])
        for option in panel["options"]:
            if option["role_id"]:
                role = guild.get_role(int(option["role_id"]))
                check_role(guild, role, reserved)
                option["label"] = role.name
    panels_from(config["panels"])

    # O rascunho pode mudar no site durante a criação de vários cargos.
    before = cog.config(guild.id)
    for panel in chosen:
        for option in panel["options"]:
            if option["role_id"]:
                continue
            role = await guild.create_role(
                name=option["label"], permissions=discord.Permissions.none(), reason="Registro de cargos",
            )
            option.update(role_id=str(role.id), label=role.name)

    if config["panels"] != before["panels"]:
        await cog.db.reload_guild_cache(guild.id)
        if before != cog.config(guild.id):
            raise PanelError("O rascunho mudou. Confira os cargos antes de publicar")
        await cog.save(guild.id, config)

    if publish_all:
        active = {p["id"] for p in chosen}
        for key in list(posts):
            if key not in active:
                await withdraw(cog, guild, config, key)

    # O Discord não move mensagens. Reuse as que continuam em ordem e só
    # republique quando a próxima ficaria antes da anterior no mesmo canal.
    last_by_channel = {}
    for panel in chosen:
        key = panel["id"]
        channel = target_channel(guild, panel["channel_id"])
        old = posts.get(key)
        message = await fetch_owned(cog, guild, old) if old else None
        post = {"panel": deepcopy(panel), "version": uuid4().hex[:12], "layout": LAYOUT_VERSION}
        if message and message.channel.id == channel.id and message.id > last_by_channel.get(channel.id, 0):
            await message.edit(**public_message(cog, guild.id, post, editing=True))
        else:
            sent = await channel.send(**public_message(cog, guild.id, post))
            if message:
                try:
                    await message.delete()
                except discord.HTTPException:
                    await sent.delete()
                    raise
            message = sent
        last_by_channel[channel.id] = message.id
        post["message_id"] = message.id
        posts[key] = post
        await cog.save(guild.id, config, field="posts")
