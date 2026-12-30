from __future__ import annotations

import asyncio
import logging
from weakref import WeakValueDictionary

from discord.ext import commands

from .editor import Editor
from .panels import PRESETS, panels_from
from .public import public_view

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
        return {"panels": panels_from(stored.get("panels", PRESETS)), "posts": stored.get("posts", {})}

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
