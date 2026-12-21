"""Saída explícita quando o Discord ainda vê a conexão sem cliente local ativo."""
import asyncio
from copy import deepcopy
import gc
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import weakref

import pytest

from test_rust_tts_voice_leave_lifecycle import TOKEN, assert_absent, leave, replay_then_leave
from test_rust_tts_voice_session_events import Events, GUILD, X, Y, connected, open_bot, state, voice


pytestmark = pytest.mark.asyncio


def lose_local_client(events, missing):
    client = events.guild.voice_client
    client.connected = False
    if missing:
        events.guild.voice_client = None
    return client


def assert_not_confirmed(message):
    send = message.channel.send
    send.assert_awaited_once()
    args, kwargs = send.await_args
    text = args[0] if args else kwargs["embed"].description
    assert text and "saí da call" not in text.lower()


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "disconnected"])
@pytest.mark.parametrize("path", [(), (X,), (Y,), (Y, X)], ids=["alone", "x", "y", "y-x"])
async def test_gateway_still_has_original_session_when_the_client_disappears(missing, path):
    events = await connected()
    events.cog._voice_auto_restore_enabled = True
    old = events.me.voice
    previous = events.db.get_tts_voice_session(GUILD)
    client = lose_local_client(events, missing)
    other = Events(await open_bot(events.db.coll, restart=True))
    expected = {}

    async def release(*, channel):
        assert channel is None and events.me.voice is old
        events.me.voice = None
        for index, target in enumerate(path):
            await other.enter(target, f"concurrent-{index}")
        expected.update(deepcopy(events.db.coll.guild))
        await events.db.reload_guild_cache(GUILD)

    events.guild.change_voice_state.side_effect = release
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        message = await leave(events, 101)
    client.disconnect.assert_not_awaited()
    events.guild.change_voice_state.assert_awaited_once_with(channel=None)
    assert events.me.voice is None
    assert events.db.coll.writes[-1][0].get(TOKEN) == previous[1]
    if path:
        assert expected[TOKEN] != previous[1]
        await events.assert_current(path[-1], expected)
    else:
        await assert_absent(events)
        message.channel.send.assert_awaited_once()
        assert "Saí da call" in message.channel.send.await_args.kwargs["embed"].description


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "disconnected"])
@pytest.mark.parametrize("replacement", ["gateway", "move", "client", "listener"])
async def test_new_connection_visible_just_before_gateway_disconnect(missing, replacement):
    events = await connected()
    old = events.me.voice
    original = events.db.get_tts_voice_session(GUILD)
    client = lose_local_client(events, missing)
    real_clear = events.cog._clear_queue_only
    target = Y if replacement == "move" else X
    successor = SimpleNamespace(
        guild=events.guild, connected=True, channel=old.channel, session_id="second",
        disconnect=AsyncMock(),
    )

    async def change_during_cleanup(*args, **kwargs):
        result = await real_clear(*args, **kwargs)
        # O gateway pode mudar antes que o listener processe o evento.
        if replacement == "gateway":
            events.me.voice = state(old.channel, "second")
        elif replacement == "move":
            events.me.voice = state(SimpleNamespace(id=Y), old.session_id)
        elif replacement == "client":
            events.guild.voice_client = successor
        else:
            await events.enter(X, "second")
        return result

    start = len(events.db.coll.writes)
    with patch.object(events.cog, "_clear_queue_only", side_effect=change_during_cleanup) as clear, \
            patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        message = await leave(events, 201)
    clear.assert_awaited_once()
    events.guild.change_voice_state.assert_not_awaited()
    client.disconnect.assert_not_awaited()
    successor.disconnect.assert_not_awaited()
    assert_not_confirmed(message)
    for query, update, _ in events.db.coll.writes[start:]:
        if TOKEN in update.get("$unset", {}):
            assert query.get(TOKEN) == original[1]
    if replacement == "listener":
        events.guild.voice_client.disconnect.assert_not_awaited()
        assert events.db.get_tts_voice_session(GUILD)[1] != original[1]
    else:
        await events.enter(target, "confirmed")
    await replay_then_leave(events, 201, 202)


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "disconnected"])
@pytest.mark.parametrize("timeout", [False, True], ids=["still-visible", "timeout"])
async def test_unconfirmed_gateway_exit_can_retry_the_original_request(missing, timeout):
    events = await connected()
    before = deepcopy(events.db.coll.guild)
    lose_local_client(events, missing)
    if timeout:
        events.guild.change_voice_state.side_effect = TimeoutError("sem resposta do gateway")
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        message = await leave(events, 301)
        events.guild.change_voice_state.assert_awaited_once_with(channel=None)
        assert_not_confirmed(message)
        await events.assert_current(X, before)

        async def release(*, channel):
            assert channel is None
            events.me.voice = None

        events.guild.change_voice_state.side_effect = release
        await leave(events, 301)
    assert events.guild.change_voice_state.await_count == 2
    assert events.me.voice is None
    await assert_absent(events)


async def test_gateway_without_a_local_binding_does_not_take_ownership_of_cache():
    active = await connected()
    observer = Events(await open_bot(active.db.coll, restart=True))
    observer.me.voice = state(active.me.voice.channel, "unassociated")
    expected = deepcopy(active.db.coll.guild)
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        message = await leave(observer, 401)
    observer.guild.change_voice_state.assert_not_awaited()
    assert_not_confirmed(message)
    await observer.assert_current(X, expected)


@pytest.mark.parametrize("missing", [True, False], ids=["removed", "disconnected"])
async def test_client_disappears_during_cleanup_but_gateway_is_still_original(missing):
    events = await connected()
    client = events.guild.voice_client
    before = events.me.voice
    real_clear = events.cog._clear_queue_only

    async def disappear(*args, **kwargs):
        result = await real_clear(*args, **kwargs)
        lose_local_client(events, missing)
        return result

    async def release(*, channel):
        assert channel is None and events.me.voice is before
        events.me.voice = None

    events.guild.change_voice_state.side_effect = release
    with patch.object(events.cog, "_clear_queue_only", side_effect=disappear), \
            patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        message = await leave(events, 402)
    client.disconnect.assert_not_awaited()
    events.guild.change_voice_state.assert_awaited_once_with(channel=None)
    assert events.me.voice is None
    await assert_absent(events)
    assert "Saí da call" in message.channel.send.await_args.kwargs["embed"].description


@pytest.mark.parametrize("client_id", ["first", None])
async def test_disconnected_client_cannot_supply_missing_gateway_identity(client_id):
    events = await connected()
    client = lose_local_client(events, False)
    client.session_id = client_id
    events.me.voice = state(client.channel, None)
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        message = await leave(events, 403)
    events.guild.change_voice_state.assert_not_awaited()
    client.disconnect.assert_not_awaited()
    assert_not_confirmed(message)


@pytest.mark.parametrize("target", [X, Y])
async def test_local_rejoin_before_gateway_acknowledges_exit(target):
    events = await connected()
    lose_local_client(events, True)
    expected = {}

    async def rejoin(*, channel):
        assert channel is None
        await events.enter(target, "local-replacement")
        expected.update(deepcopy(events.db.coll.guild))

    events.guild.change_voice_state.side_effect = rejoin
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        message = await leave(events, 404)
    events.guild.change_voice_state.assert_awaited_once_with(channel=None)
    events.guild.voice_client.disconnect.assert_not_awaited()
    assert_not_confirmed(message)
    await events.assert_current(target, expected)
    await replay_then_leave(events, 404, 405)


async def test_many_gateway_failures_do_not_retain_messages_or_leave_guild_state():
    events = await connected()
    lose_local_client(events, True)
    # Cada chamada cria sua própria exceção. Reutilizá-la acumularia tracebacks no dublê.
    events.guild.change_voice_state.side_effect = TimeoutError
    messages = []
    for ident in range(501, 521):
        packet = await leave(events, ident)
        assert_not_confirmed(packet)
        messages.append(weakref.ref(packet.channel.send))
        del packet
    await asyncio.sleep(0)
    gc.collect()
    assert not any(ref() for ref in messages)
    cog = events.cog
    assert len(cog._voice_leave_commands) == 1
    assert cog._voice_leave_commands[GUILD].message_id == 520
    await cog.on_guild_remove(events.guild)
    for mapping in (cog._voice_leave_commands, cog._voice_bindings, cog._pending_voice_exits,
                    cog._voice_restore_targets, cog._runtime_voice_restore_tasks):
        assert GUILD not in mapping
