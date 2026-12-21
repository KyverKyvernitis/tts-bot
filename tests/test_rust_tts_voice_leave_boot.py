"""Rodada 6. Uma saída explícita durante a restauração deve impedir nova conexão."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from test_rust_tts_guild_writes import Collection, GUILD, open_bot, publish
from test_rust_tts_voice_leave_dispatch import (
    CHANNEL, TOKEN, check_reader, enter_route, targets_original,
)
from test_rust_tts_voice_leave_lifecycle import leave, release_on_disconnect
from test_rust_tts_voice_session_events import Events, X, Y, state, voice


pytestmark = pytest.mark.asyncio


def boot_channel(db):
    """Um novo cog com acesso ao canal original, ocupado por uma pessoa."""
    events = Events(db)
    events.cog._voice_auto_restore_enabled = True
    channel = Mock(spec=voice.discord.VoiceChannel, id=X, members=[SimpleNamespace(bot=False)])
    events.guild.get_channel = lambda channel_id: channel if channel_id == X else None
    events.cog._diagnose_voice_connect_precheck = lambda *_: None
    events.cog._schedule_voice_failure_report = Mock()
    return events, channel


def visible_client(events, channel):
    gateway_id = f"restored-{channel.connect.await_count}"
    events.me.voice = state(channel, gateway_id)
    events.guild.voice_client = SimpleNamespace(
        guild=events.guild, channel=channel, session_id=gateway_id, connected=True,
        disconnect=AsyncMock(),
    )
    return release_on_disconnect(events)


async def restore_after_restart(db):
    """Contar tentativas físicas no boot posterior à saída, inclusive as que falharem."""
    events, channel = boot_channel(db)
    channel.connect = AsyncMock(side_effect=lambda **kwargs: visible_client(events, channel))
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        await events.cog._restore_voice_sessions_after_ready()
    return channel.connect.await_count


async def startup():
    coll = Collection()
    publish(coll, 10)
    initial = deepcopy(coll.docs)
    previous = Events(await open_bot(coll))
    await previous.enter(X, "previous")
    events, channel = boot_channel(await open_bot(coll, restart=True))
    original = events.db.get_tts_voice_session(GUILD)
    assert original and original[0] == X and original[1]
    return events, channel, initial


async def check_finished(events, channel, initial, expected):
    channel.connect.assert_awaited_once()
    assert events.guild.voice_client is events.me.voice is None
    coll = events.db.coll
    db = await open_bot(coll, restart=True)
    check_reader(db, expected)
    initial[0][CHANNEL] = expected[0]
    if expected[1]:
        initial[0][TOKEN] = expected[1]
    assert coll.docs == initial
    assert await db.reload_guild_cache(GUILD) == initial[0]
    check_reader(db, expected)


@pytest.mark.parametrize("phase", ["during", "listener", "after", "listener-first"])
@pytest.mark.parametrize("route", [(), (X,), (Y,), (Y, X)], ids=["alone", "x", "y", "yx"])
async def test_leave_while_restoring(phase, route):
    events, channel, initial = await startup()
    coll = events.db.coll
    visible, resume = asyncio.Event(), asyncio.Event()

    async def connect(**kwargs):
        client = visible_client(events, channel)
        if channel.connect.await_count == 1 and phase != "after":
            visible.set()
            await resume.wait()
        return client

    channel.connect = AsyncMock(side_effect=connect)
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        restoring = asyncio.create_task(events.cog._restore_voice_sessions_after_ready())
        try:
            if phase == "after":
                await asyncio.wait_for(restoring, timeout=5)
            else:
                # O cliente já está visível, mas connect() ainda não retornou.
                await asyncio.wait_for(visible.wait(), timeout=5)
            client = events.guild.voice_client
            assert client.connected and events.me.voice.channel.id == X
            if phase == "listener":
                before = state(None, client.session_id)
                await events.cog.on_voice_state_update(events.me, before, events.me.voice)
            elif phase == "listener-first":
                events.guild.voice_client = None
                before = state(None, client.session_id)
                await events.cog.on_voice_state_update(events.me, before, events.me.voice)
                events.guild.voice_client = client

            owner = events.db.get_tts_voice_session(GUILD)
            expected = (0, None)
            if route:
                external = Events(await open_bot(coll, restart=True))
                await enter_route(external, route, owner)
                expected = external.db.get_tts_voice_session(GUILD)
                await events.db.reload_guild_cache(GUILD)
                assert events.db.get_tts_voice_session(GUILD) == expected

            start = len(coll.writes)
            message = await leave(events, 102)
            message.channel.send.assert_awaited_once()
            client.disconnect.assert_awaited_once()
            assert not client.connected
            assert all(not upsert and targets_original(query, owner)
                       for query, _, upsert in coll.writes[start:])
        finally:
            resume.set()
            await asyncio.wait_for(restoring, timeout=5)

    await check_finished(events, channel, initial, expected)


async def test_real_clock_leave_before_connect_returns_with_gateway_exit():
    events, channel, initial = await startup()
    exits = []

    async def connect(**kwargs):
        client = visible_client(events, channel)
        if channel.connect.await_count == 1:
            async def disconnect(*, force):
                client.connected = False
                await events.deliver_exit(events.me.voice)

            client.disconnect.side_effect = disconnect
            message = await leave(events, 102)
            exits.append((client, message))
        return client

    channel.connect = AsyncMock(side_effect=connect)
    # Conservar as esperas reais de inicialização e de repetição do boot.
    await events.cog._restore_voice_sessions_after_ready()
    (client, message), = exits
    client.disconnect.assert_awaited_once()
    message.channel.send.assert_awaited_once()
    await check_finished(events, channel, initial, (0, None))
