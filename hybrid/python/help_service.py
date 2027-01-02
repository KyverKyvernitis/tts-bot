"""Abertura da ajuda pela Utility original, sem cliente ou envio ao Discord."""

import asyncio
from collections import OrderedDict
from types import SimpleNamespace

import discord

from cogs.utility import Utility
from utility.help_center import HelpCenterView


class _HelpCog(Utility):
    def _start_core_worker_auto_wake_task(self):
        # O auxiliar não opera o worker nem a conexão do bot.
        pass

    def _track_help_card(self, message, edit):
        # Somente o núcleo conhece a mensagem entregue. Sem registro ou timer
        # para uma publicação que o auxiliar não fez.
        pass


class _Capture:
    def __init__(self, request):
        self.source = request["source"]
        self.actor = int(request["actor_id"])
        self.deferred = False
        self.view = None

    def is_done(self):
        return self.deferred

    async def defer(self, *, ephemeral, thinking):
        if self.source != "slash" or self.deferred or ephemeral is not True or thinking is not True:
            raise RuntimeError
        self.deferred = True

    async def send(self, *, view, allowed_mentions):
        if (self.view is not None or self.deferred != (self.source == "slash")
                or not isinstance(view, HelpCenterView) or view.source != self.source
                or view.owner.id != self.actor
                or allowed_mentions.to_dict() != discord.AllowedMentions.none().to_dict()):
            raise RuntimeError
        self.view = view
        return SimpleNamespace(edit=None)


async def _empty_commands(**kwargs):
    return []


async def _ignore_delete():
    # A remoção da mensagem prefixada não é uma ação deste contrato.
    pass


def _event(request, capture):
    # O contrato não transfere cargos nem autorizações administrativas.
    role = SimpleNamespace(permissions=discord.Permissions.none())
    guild = SimpleNamespace(id=int(request["guild_id"]), owner_id=None, default_role=role)
    actor = discord.Member(
        data={"user": {"id": capture.actor, "bot": False}, "roles": [], "flags": 0},
        guild=guild, state=SimpleNamespace(store_user=lambda data: SimpleNamespace(**data)),
    )
    channel = SimpleNamespace(id=int(request["channel_id"]), send=capture.send)
    event = SimpleNamespace(id=int(request["event_id"]), guild=guild, channel=channel)
    if capture.source == "prefix":
        event.author = actor
        event.content = request["bot_prefix"] + "help"
        if request["subject"]:
            event.content += " " + request["subject"]
        event.delete = _ignore_delete
    else:
        event.user = actor
        event.response = capture
        event.edit_original_response = capture.send
        event.app_permissions = discord.Permissions.none()
    return event


class HelpService:
    def __init__(self):
        self.bot = SimpleNamespace(
            get_cog=lambda _: None, get_emoji=lambda _: None,
            tree=SimpleNamespace(fetch_commands=_empty_commands),
            _help_activities=OrderedDict(),
        )
        self.cog = _HelpCog(self.bot)
        self.lock = asyncio.Lock()

    async def respond(self, request):
        capture = _Capture(request)
        event = _event(request, capture)
        # O prefixo autenticado é o desta admissão, inclusive numa troca
        # dentro dos cinco segundos de cache da cog. Isole também a permissão.
        async with self.lock:
            self.bot.settings_db = SimpleNamespace(
                get_guild_tts_defaults=lambda _: {"bot_prefix": request["bot_prefix"]}
            )
            try:
                if capture.source == "prefix":
                    await self.cog.on_message(event)
                else:
                    await self.cog.help_command.callback(self.cog, event, request["subject"])
            finally:
                self.bot.settings_db = None
                self.bot._help_activities.clear()
                self.cog._app_command_id_cache.clear()
                self.cog._help_prefix_cache.clear()
                self.cog._help_permission_cache.clear()

        view = capture.view
        if view is None:
            raise RuntimeError
        payload = dict(
            action="help_card", actor_id=request["actor_id"], source=capture.source,
            ephemeral=capture.deferred, components=view.to_components(),
        )
        return payload, view, True
