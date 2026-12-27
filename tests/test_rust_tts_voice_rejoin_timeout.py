"""Rodada 8. Uma nova entrada após as duas limpezas do discord.py."""
import asyncio
from functools import partial
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import discord
from discord.state import ConnectionState
from discord.voice_state import ConnectionFlowState, VoiceConnectionState
import pytest

from test_rust_tts_voice_leave_confirmation import reply
from test_rust_tts_voice_leave_dispatch import check_reader, targets_original
from test_rust_tts_voice_leave_lifecycle import leave
from test_rust_tts_voice_restore_overlap import prepare_restore, start_restore
from test_rust_tts_voice_session_events import GUILD, X, Y, open_bot, state, voice
from cogs.tts.prefix import dispatch_prefix_control_command, match_prefix_control_command


class Registry(ConnectionState):
    """Expor o registro real da biblioteca no bot e na guilda simulados."""

    def __init__(self, events):
        self.guild = events.guild
        self.bot = events.cog.bot
        self.bot._connection = self
        self.loop = asyncio.get_running_loop()
        self._voice_clients = {}
        self.seen = []

    def _get_client(self):
        return self.bot

    def _add_voice_client(self, guild_id, client):
        assert guild_id == GUILD and self._get_voice_client(guild_id) is None
        assert type(client) is discord.VoiceClient
        super()._add_voice_client(guild_id, client)
        self.guild.voice_client = client
        self.bot.voice_clients = self.voice_clients
        self.seen.append(client)

    def _remove_voice_client(self, guild_id):
        assert guild_id == GUILD
        super()._remove_voice_client(guild_id)
        self.guild.voice_client = self._get_voice_client(guild_id)
        self.bot.voice_clients = self.voice_clients

    def attach(self, channel, source):
        channel.guild = self.guild
        channel._state = self
        channel._get_voice_client_key = MethodType(discord.VoiceChannel._get_voice_client_key, channel)
        connect = MethodType(discord.VoiceChannel.connect, channel)
        channel.connect = partial(connect, timeout=0.12) if source == "clock" else connect


def new_session(session, original, destination):
    if not session or session[0] != destination or not session[1]:
        return False
    token = UUID(session[1])
    return token.int != 0 and token != UUID(original[1])


async def expire_restore(events, registry, mode, phase, source):
    guild = events.guild
    waiting, resume = asyncio.Event(), asyncio.Event()
    calls = []

    async def gateway(*, channel, **kwargs):
        calls.append(("join" if channel else "leave", guild.voice_client is not None))
        if channel:
            if source == "throw":
                raise TimeoutError("sem resposta do gateway")
            return
        # A segunda chamada remove a conexão ainda registrada. Na terceira,
        # a biblioteca já removeu o cliente, mas ainda espera o gateway.
        if len(calls) == phase:
            waiting.set()
            await resume.wait()
        events.me.voice = None
        signal = registry.seen[-1]._connection._disconnected
        asyncio.get_running_loop().call_soon(signal.set)

    guild.change_voice_state.side_effect = gateway
    task = await start_restore(events, mode)
    try:
        await asyncio.wait_for(waiting.wait(), timeout=4)
        assert GUILD in events.cog._voice_restore_targets and not task.done()
        assert (guild.voice_client is not None) == (phase == 2)
        assert events.me.voice is None and registry.seen[0].session_id is None
        answer = reply((await leave(events, 102)).channel.send)
        assert "confirmar" in answer and "Saí da call" not in answer
    finally:
        resume.set()
        await asyncio.wait_for(task, timeout=4)
    assert calls == [("join", True), ("leave", True), ("leave", False)]
    assert guild.voice_client is events.me.voice is None and not registry.bot.voice_clients
    assert events.db.get_tts_voice_session(GUILD) is None


async def explicit_join(events, registry, target):
    async def accept(connection, **kwargs):
        assert len(registry.seen) == 2 and registry.seen[0] is not registry.seen[1]
        connection.session_id = "fresh"
        connection.state = ConnectionFlowState.connected
        events.me.voice = state(target, "fresh")
        await events.cog.on_voice_state_update(events.me, state(None, "fresh"), events.me.voice)

    message = SimpleNamespace(
        guild=events.guild, id=200, content="_join", channel=SimpleNamespace(send=AsyncMock()),
        author=SimpleNamespace(id=55, voice=state(target, "member")),
    )
    command = match_prefix_control_command(message.content, "_")
    # Apenas o segundo transporte recebe uma conexão bem-sucedida.
    with (
        patch.object(VoiceConnectionState, "_inner_connect", accept),
        patch.object(VoiceConnectionState, "_poll_voice_ws", new=AsyncMock()),
    ):
        assert await dispatch_prefix_control_command(events.cog, message, command)
    assert "Entrei na call" in reply(message.channel.send)
    winner = events.guild.voice_client
    assert winner is registry.seen[1] and winner.is_connected() and winner.channel is target
    assert winner.session_id == events.me.voice.session_id == "fresh"
    return winner


async def rejoin(events, channel, mode, phase, destination, source):
    registry = Registry(events)
    registry.attach(channel, source)
    sleep = asyncio.sleep

    async def fast(seconds, *args, **kwargs):
        # Conservar o timeout real de 120 ms, encurtar só as esperas de restauração.
        return await sleep(0 if seconds in (4, 6) else seconds, *args, **kwargs)

    with patch("discord.voice_state.SocketReader"), patch.object(voice.asyncio, "sleep", fast):
        await expire_restore(events, registry, mode, phase, source)
        target = channel
        if destination != X:
            target = Mock(spec=discord.VoiceChannel, id=destination, members=[SimpleNamespace(bot=False)])
            registry.attach(target, source)
        winner = await explicit_join(events, registry, target)
        published = events.db.get_tts_voice_session(GUILD)
        await events.cog.on_voice_state_update(events.me, events.me.voice, events.me.voice)
        (await leave(events, 102)).channel.send.assert_not_awaited()
        assert events.guild.voice_client is winner and winner.is_connected()
        await events.db.reload_guild_cache(GUILD)
        assert events.db.get_tts_voice_session(GUILD) == published
        reused = await events.cog._ensure_connected(events.guild, target)
        assert len(registry.seen) == 2 and events.guild.voice_client is winner and winner.is_connected()
        assert events.db.get_tts_voice_session(GUILD) == published
        return published, reused is winner


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("phase", [2, 3], ids=["registered", "removed"])
@pytest.mark.parametrize("destination", [X, Y], ids=["x", "y"])
@pytest.mark.parametrize("source", ["clock", "throw"])
async def test_rejoin_after_restore_timeout(mode, phase, destination, source):
    events, channel = await prepare_restore(mode)
    original = events.db.get_tts_voice_session(GUILD)
    session, reused = await rejoin(events, channel, mode, phase, destination, source)
    coll = events.db.coll
    fresh = await open_bot(coll, restart=True)
    assert fresh.get_tts_voice_session(GUILD) == session
    check_reader(fresh, session or (0, None))

    # O comando 103 é novo e deve encerrar o cliente, inclusive na base com a regressão.
    start = len(coll.writes)
    assert "Saí da call" in reply((await leave(events, 103)).channel.send)
    assert events.guild.voice_client is events.me.voice is None and not events.cog.bot.voice_clients
    check_reader(await open_bot(coll, restart=True), (0, None))
    assert new_session(session, original, destination) and reused, (session, reused)
    (query, _, upsert), = coll.writes[start:]
    assert targets_original(query, session) and not upsert
