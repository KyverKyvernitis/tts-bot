from __future__ import annotations

import asyncio
import logging
from weakref import WeakValueDictionary

import discord
from discord.ext import commands

from .editor import Editor
from .names import registration_drafts
from .panels import panel_message
from .public import public_message, public_view
from .publish import fetch_owned
from .sync import synchronize

log = logging.getLogger(__name__)


class SelfRoles(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.settings_db
        self.locks = WeakValueDictionary()

    def member_lock(self, gid: int, uid: int):
        return self.locks.setdefault((gid, uid), asyncio.Lock())

    def config(self, gid):
        stored = self.db.get_self_roles_config(gid)
        return {"panels": registration_drafts(stored), "posts": stored.get("posts", {})}

    async def save(self, gid, config, *, field="panels"):
        await self.db.set_self_roles_config(gid, field, config[field])

    async def cog_load(self):
        for gid in self.db.guild_cache:
            posts = self.db.get_self_roles_config(gid).get("posts", {})
            for post in posts.values():
                try:
                    self.bot.add_view(public_view(self, gid, post), message_id=post["message_id"])
                except (KeyError, TypeError, ValueError):
                    log.exception("Falha ao restaurar menu de cargos do servidor %s", gid)
        if self.bot.is_ready():
            await self.on_ready()

    @commands.Cog.listener()
    async def on_ready(self):
        for gid, doc in list(self.db.guild_cache.items()):
            if not (doc.get("self_roles") or {}).get("posts"):
                continue
            guild = self.bot.get_guild(gid)
            if guild and guild.me:
                async with self.member_lock(gid, 0):
                    await self._upgrade_posts(guild)

    async def _upgrade_posts(self, guild):
        # Use somente a versão já publicada. O rascunho pode ter outras opções.
        stored = self.db.get_self_roles_config(guild.id)
        changed = False
        for post in stored.get("posts", {}).values():
            try:
                panel = post["panel"]
                if "message" in panel:
                    continue
                message = await fetch_owned(self, guild, post)
                if not message:
                    continue
                payload = public_message(self, guild, message.channel, post)
                expected = payload["view"].children[0].custom_id
                if not any(
                    getattr(child, "custom_id", None) == expected
                    for row in message.components for child in getattr(row, "children", ())
                ):
                    continue
                await message.edit(**payload)
                panel["message"] = panel_message(panel)
                changed = True
            except (discord.HTTPException, KeyError, TypeError, ValueError) as exc:
                log.warning("Não consegui atualizar o registro em %s: %s", guild.id, exc)
        if changed:
            await self.save(guild.id, stored, field="posts")

    async def sync_roles(self, guild: discord.Guild) -> str:
        lock = self.member_lock(guild.id, 0)
        if lock.locked():
            return "Aguarde a atualização dos cargos em andamento"
        async with lock:
            return await synchronize(self, guild)

    @commands.command(name="cargos")
    @commands.guild_only()
    async def cargos(self, ctx):
        if not ctx.author.guild_permissions.administrator:
            await ctx.send("Só administradores podem configurar os cargos")
            return
        async with self.member_lock(ctx.guild.id, 0):
            await self.db.reload_guild_cache(ctx.guild.id)
            editor = Editor(self, ctx)
        editor.message = await ctx.send(**editor.payload())
