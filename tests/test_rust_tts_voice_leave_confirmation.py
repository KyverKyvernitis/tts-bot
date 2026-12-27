"""Saída explícita. Separar a resposta ao usuário da mera aceitação do comando."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from test_rust_tts_voice_leave_boot import startup, visible_client
from test_rust_tts_voice_leave_lifecycle import leave, release_on_disconnect
from test_rust_tts_voice_session_events import Events, GUILD, X, Y, connected, open_bot, state, voice


pytestmark = pytest.mark.asyncio


def reply(send):
    send.assert_awaited_once()
    args, kwargs = send.await_args
    if args:
        return args[0]
    embed = kwargs["embed"]
    return f"{embed.title} {embed.description}"


@pytest.mark.parametrize("source", ["prefix", "panel"])
@pytest.mark.parametrize("phase", ["before", "after"])
async def test_unknown_write_never_announces_success(source, phase):
    events = await connected()
    db = events.db
    original = db.get_tts_voice_session(GUILD)
    release_on_disconnect(events)
    db.coll.timeout = phase
    if source == "prefix":
        sent = (await leave(events, 101)).channel.send
    else:
        sent = AsyncMock()
        await events.cog._leave_from_panel(SimpleNamespace(
            id=101, guild=events.guild, user=SimpleNamespace(voice=events.me.voice),
            response=SimpleNamespace(send_message=sent),
        ))
    assert events.guild.voice_client is None and db.coll.timeout is None
    text = reply(sent)
    assert "Saí da call" not in text and "confirm" in text.lower()
    assert (await open_bot(db.coll, restart=True)).get_tts_voice_session(GUILD) == (
        original if phase == "before" else None
    )
    result = await leave(events, 102)
    assert "Saí da call" in reply(result.channel.send)
    assert db.coll.writes[-1][0]["tts_voice_session_id"] == original[1]
    assert (await open_bot(db.coll, restart=True)).get_tts_voice_session(GUILD) is None


@pytest.mark.parametrize("route", [(), (X,), (Y,), (Y, X)])
async def test_new_id_after_expiry_only_reconciles_the_original_pair(route):
    events = await connected()
    db = events.db
    original = db.get_tts_voice_session(GUILD)
    release_on_disconnect(events)
    db.coll.timeout = "before"
    with patch.object(voice, "_VOICE_LEAVE_RETRY_SECONDS", 0):
        await leave(events, 101)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    other = Events(await open_bot(db.coll, restart=True))
    for index, channel in enumerate(route):
        await other.enter(channel, f"other-{index}")
    winner = other.db.get_tts_voice_session(GUILD) if route else None
    await db.reload_guild_cache(GUILD)
    start = len(db.coll.writes)
    assert not (await leave(events, 101)).channel.send.await_count
    assert len(db.coll.writes) == start
    response = await leave(events, 102)
    assert len(db.coll.writes) == start + 1, "a saída nova deve tentar apenas o par original"
    (query, _, upsert), = db.coll.writes[start:]
    assert not upsert and (query["tts_voice_channel_id"], query["tts_voice_session_id"]) == original
    assert (await open_bot(db.coll, restart=True)).get_tts_voice_session(GUILD) == winner
    assert ("Saí da call" in reply(response.channel.send)) == (not route)


async def test_cache_alone_does_not_authorize_success_or_delete():
    other = await connected()
    original = other.db.get_tts_voice_session(GUILD)
    events = Events(await open_bot(other.db.coll, restart=True))
    start = len(other.db.coll.writes)
    result = await leave(events, 102)
    assert "Saí da call" not in reply(result.channel.send)
    assert len(other.db.coll.writes) == start
    assert (await open_bot(other.db.coll, restart=True)).get_tts_voice_session(GUILD) == original


async def test_client_seen_before_listener_does_not_belong_to_cached_session():
    other = await connected()
    events = Events(await open_bot(other.db.coll, restart=True))
    original = events.db.get_tts_voice_session(GUILD)
    channel = other.guild.voice_client.channel
    events.me.voice = state(channel, "next")
    client = events.guild.voice_client = SimpleNamespace(
        guild=events.guild, channel=channel, connected=True, session_id="next", disconnect=AsyncMock(),
    )
    result = await leave(events, 102)
    client.disconnect.assert_not_awaited()
    events.guild.change_voice_state.assert_not_awaited()
    assert "Saí da call" not in reply(result.channel.send)
    assert (await open_bot(events.db.coll, restart=True)).get_tts_voice_session(GUILD) == original
    await events.cog.on_voice_state_update(events.me, state(None, "next"), events.me.voice)
    release_on_disconnect(events)
    await leave(events, 103)
    client.disconnect.assert_awaited_once()


async def test_gateway_change_during_last_read_prevents_false_success():
    events, channel, _ = await startup()
    events.db.coll.guild["tts_voice_channel_id"] = 0
    events.db.coll.guild.pop("tts_voice_session_id")
    await events.db.reload_guild_cache(GUILD)
    reload_cache = events.db.reload_guild_cache

    async def reload_and_arrive(guild_id):
        document = await reload_cache(guild_id)
        events.me.voice = state(channel, "next")
        return document

    with patch.object(events.db, "reload_guild_cache", reload_and_arrive):
        result = await leave(events, 102)
    assert "Saí da call" not in reply(result.channel.send)
    events.guild.change_voice_state.assert_not_awaited()


async def test_explicit_leave_revokes_runtime_before_waiting_for_queue():
    events = await connected()
    cog = events.cog
    cog._voice_auto_restore_enabled = True
    cog._get_guild_toggle_value = AsyncMock(return_value=False)
    await events.deliver_exit(events.me.voice)
    task = cog._runtime_voice_restore_tasks[GUILD]
    clear = cog._clear_queue_only
    checked = []

    async def observe(*args, **kwargs):
        checked.append(GUILD not in cog._runtime_voice_restore_tasks
                       and GUILD not in getattr(cog, "_voice_restore_reservations", {}))
        return await clear(*args, **kwargs)

    try:
        with patch.object(cog, "_clear_queue_only", observe):
            result = await leave(events, 102)
        assert checked == [True]
        assert "Saí da call" in reply(result.channel.send)
        assert (await open_bot(events.db.coll, restart=True)).get_tts_voice_session(GUILD) is None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("missing", [False, True])
async def test_cancel_before_gateway_effect_keeps_proof_for_next_id(missing):
    events = await connected()
    original = events.db.get_tts_voice_session(GUILD)
    events.guild.voice_client.connected = False
    if missing:
        events.guild.voice_client = None
    with patch.object(events.cog, "_clear_queue_only", side_effect=asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await leave(events, 101)
    assert events.db.get_tts_voice_session(GUILD) == original
    events.guild.change_voice_state.assert_not_awaited()

    async def release(*, channel):
        assert channel is None
        events.me.voice = None

    events.guild.change_voice_state.side_effect = release
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        result = await leave(events, 102)
    events.guild.change_voice_state.assert_awaited_once_with(channel=None)
    assert "Saí da call" in reply(result.channel.send)
    assert (await open_bot(events.db.coll, restart=True)).get_tts_voice_session(GUILD) is None


async def test_leave_during_startup_delay_never_opens_connection():
    events, channel, _ = await startup()
    channel.connect = AsyncMock(side_effect=lambda **kwargs: visible_client(events, channel))
    messages = []

    async def startup_delay(_):
        if not messages:
            messages.append(await leave(events, 102))

    with patch.object(voice.asyncio, "sleep", startup_delay):
        await events.cog._restore_voice_sessions_after_ready()
    channel.connect.assert_not_awaited()
    assert "Saí da call" in reply(messages[0].channel.send)
    assert (await open_bot(events.db.coll, restart=True)).get_tts_voice_session(GUILD) is None


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("replacement, remote", [
    pytest.param(None, False, id="alone"), pytest.param(X, False, id="same"),
    pytest.param(Y, False, id="other"), pytest.param(X, True, id="same-with-winner"),
])
async def test_late_connect_after_explicit_leave(mode, replacement, remote):
    events, channel, _ = await startup()
    if mode == "runtime":
        await events.enter(X, "before-drop")
        events.cog._runtime_should_restore_voice = AsyncMock(return_value=True)
    responses, clients = [], []
    winner = None

    async def connect(**kwargs):
        nonlocal winner
        if not responses:
            responses.append(await leave(events, 102))
        client = visible_client(events, channel)
        clients.append(client)
        await events.cog.on_voice_state_update(events.me, state(None, client.session_id), events.me.voice)
        if replacement == X:
            # O mesmo canal recebe uma nova sessão antes de connect() devolver
            # o cliente antigo. O listener não pode confundir as duas chegadas.
            events.me.voice = state(channel, "replacement")
            events.guild.voice_client = SimpleNamespace(
                guild=events.guild, channel=channel, connected=True,
                session_id="replacement", disconnect=AsyncMock(),
            )
            await events.cog.on_voice_state_update(events.me, state(None, "replacement"), events.me.voice)
            if remote:
                other = Events(await open_bot(events.db.coll, restart=True))
                await other.enter(X, "other-process")
                winner = other.db.get_tts_voice_session(GUILD)
                await events.db.reload_guild_cache(GUILD)
        elif replacement == Y:
            await events.enter(Y, "replacement")
        return client

    channel.connect = AsyncMock(side_effect=connect)
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        if mode == "boot":
            await events.cog._restore_voice_sessions_after_ready()
        else:
            await events.deliver_exit(events.me.voice)
            await asyncio.wait_for(events.cog._runtime_voice_restore_tasks[GUILD], timeout=3)
    channel.connect.assert_awaited_once()
    assert "Saí da call" not in reply(responses[0].channel.send)
    db = await open_bot(events.db.coll, restart=True)
    if replacement:
        clients[0].disconnect.assert_not_awaited()
        events.guild.voice_client.disconnect.assert_not_awaited()
        assert db.get_tts_voice_channel_id(GUILD) == replacement
        assert db.get_tts_voice_session(GUILD)[1]
        if remote:
            assert db.get_tts_voice_session(GUILD) == winner
        client = release_on_disconnect(events)
        await leave(events, 103)
        client.disconnect.assert_awaited_once()
    else:
        clients[0].disconnect.assert_awaited_once()
        assert events.guild.voice_client is events.me.voice is None
        assert db.get_tts_voice_session(GUILD) is None
    assert (await open_bot(events.db.coll, restart=True)).get_tts_voice_session(GUILD) == winner
    for mapping in (events.cog._voice_restore_origins, events.cog._voice_restore_reservations,
                    events.cog._voice_restore_targets, events.cog._voice_disconnecting,
                    getattr(events.cog, "_voice_restore_arrivals", {})):
        assert GUILD not in mapping


@pytest.mark.parametrize("arrival", ["already-visible", "during-reload"])
async def test_boot_must_not_disconnect_an_unassociated_gateway(arrival):
    events, channel, _ = await startup()
    gateway = state(channel, "unrelated")
    original = events.db.get_tts_voice_session(GUILD)
    if arrival == "already-visible":
        events.me.voice = gateway
    reload_cache = events.db.reload_guild_cache

    async def reload_and_arrive(guild_id):
        document = await reload_cache(guild_id)
        events.me.voice = gateway
        return document

    channel.connect = AsyncMock()
    with patch.object(events.db, "reload_guild_cache", reload_and_arrive), \
            patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        await events.cog._restore_voice_sessions_after_ready()
    events.guild.change_voice_state.assert_not_awaited()
    channel.connect.assert_not_awaited()
    assert events.me.voice is gateway
    assert (await open_bot(events.db.coll, restart=True)).get_tts_voice_session(GUILD) == original
