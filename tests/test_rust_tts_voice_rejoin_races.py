"""Intercalar eventos e escritas após a remoção do cliente que expirou."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from cogs.tts.prefix import dispatch_prefix_control_command, match_prefix_control_command
from test_rust_tts_voice_leave_boot import restore_after_restart
from test_rust_tts_voice_leave_confirmation import reply
from test_rust_tts_voice_leave_lifecycle import (
    TOKEN, assert_absent, leave, release_on_disconnect, running_queue,
)
from test_rust_tts_voice_restore_overlap import prepare_restore, start_restore
from test_rust_tts_voice_session_events import Events, GUILD, X, Y, open_bot, state, voice


pytestmark = pytest.mark.asyncio


async def expire(mode):
    events, channel = await prepare_restore(mode)
    original = events.db.get_tts_voice_session(GUILD)
    removed, finish = asyncio.Event(), asyncio.Event()

    async def timeout(**kwargs):
        # A biblioteca já retirou o cliente. O segundo disconnect ainda aguarda.
        removed.set()
        await finish.wait()
        raise TimeoutError("a tentativa inicial expirou")

    channel.connect = AsyncMock(side_effect=timeout)
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        task = await start_restore(events, mode)
        try:
            await asyncio.wait_for(removed.wait(), 3)
            assert events.guild.voice_client is events.me.voice is None
            answer = reply((await leave(events, 102)).channel.send)
        finally:
            finish.set()
            await asyncio.wait_for(task, 3)
    channel.connect.assert_awaited_once()
    assert "Saí da call" not in answer
    assert events.db.coll.writes[-1][0][TOKEN] == original[1]
    await assert_absent(events)
    return events, channel


async def join(events, channel, ident):
    message = SimpleNamespace(
        id=ident, guild=events.guild, content="_join", channel=SimpleNamespace(send=AsyncMock()),
        author=SimpleNamespace(id=55, voice=state(channel, "member")),
    )
    command = match_prefix_control_command(message.content, "_")
    assert command.kind == "join"
    assert await dispatch_prefix_control_command(events.cog, message, command)
    return reply(message.channel.send)


def install_client(events, channel, sid, *, notify=True):
    client = SimpleNamespace(
        guild=events.guild, channel=channel, connected=False, session_id=None,
        disconnect=AsyncMock(),
    )

    async def arrive(target):
        before = events.me.voice or state(None, sid)
        client.connected, client.channel, client.session_id = True, target, sid
        events.me.voice = state(target, sid)
        if notify:
            await events.cog.on_voice_state_update(events.me, before, events.me.voice)

    async def connect(**kwargs):
        events.guild.voice_client = client
        await arrive(channel)
        return client

    channel.connect = AsyncMock(side_effect=connect)
    client.move_to = AsyncMock(side_effect=arrive)
    return client


async def check_connection(events, client):
    channel = client.channel
    assert events.guild.voice_client is client and client.connected
    pair = events.db.get_tts_voice_session(GUILD)
    assert pair and pair[0] == channel.id and pair[1]
    saved = deepcopy(events.db.coll.guild)
    assert await events.cog._ensure_connected(events.guild, channel) is client
    await events.assert_current(channel.id, saved)
    return pair


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("sid", ["fresh", None], ids=["identified", "client-only"])
@pytest.mark.parametrize("notify", [False, True], ids=["return-first", "listener-first"])
async def test_old_events_across_explicit_x_y_x(mode, sid, notify):
    events, x = await expire(mode)
    y = Mock(spec=voice.discord.VoiceChannel, id=Y, members=[SimpleNamespace(bot=False)])
    old = state(x, "expired")
    client = install_client(events, x, sid, notify=notify)
    sessions = set()
    for ident, destination in enumerate((x, y, x), start=200):
        assert "Entrei na call" in await join(events, destination, ident)
        pair = await check_connection(events, client)
        assert pair[1] not in sessions
        sessions.add(pair[1])
        start = len(events.db.coll.writes)
        await events.cog.on_voice_state_update(events.me, state(None, "expired"), old)
        await events.cog.on_voice_state_update(events.me, events.me.voice, events.me.voice)
        await events.deliver_exit(old)
        (await leave(events, 102)).channel.send.assert_not_awaited()
        assert len(events.db.coll.writes) == start
        assert await check_connection(events, client) == pair
    x.connect.assert_awaited_once()
    assert client.move_to.await_count == 2
    client.disconnect.assert_not_awaited()
    release_on_disconnect(events)
    async with running_queue(events, pending=True) as (queue, worker):
        (await leave(events, 102)).channel.send.assert_not_awaited()
        assert queue.queue.qsize() == 1 and not worker.done()
        assert "Saí da call" in reply((await leave(events, 103)).channel.send)
        assert worker.cancelled() and queue.queue.empty()
    client.disconnect.assert_awaited_once()
    assert events.db.coll.writes[-1][0][TOKEN] == pair[1]
    await assert_absent(events)


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("phase", ["before", "after"])
async def test_uncertain_writes_keep_the_new_entry_identity(mode, phase):
    events, channel = await expire(mode)
    coll = events.db.coll
    client = install_client(events, channel, "fresh", notify=False)
    start = len(coll.writes)
    coll.timeout = phase
    answer = await join(events, channel, 200)
    assert coll.timeout is None, "a entrada explícita não tentou publicar sua identidade"
    if not events.db.get_tts_voice_session(GUILD):
        assert "Entrei na call" not in answer
    attempted = coll.writes[start][1]["$set"][TOKEN]
    await events.cog.on_voice_state_update(events.me, state(None, "fresh"), events.me.voice)
    assert await check_connection(events, client) == (X, attempted)
    (await leave(events, 102)).channel.send.assert_not_awaited()
    client.disconnect.assert_not_awaited()

    release_on_disconnect(events)
    coll.timeout = phase
    answer = reply((await leave(events, 103)).channel.send)
    assert coll.timeout is None
    assert "Saí da call" not in answer and "confirm" in answer.lower()
    assert coll.writes[-1][0][TOKEN] == attempted
    assert "Saí da call" in reply((await leave(events, 104)).channel.send)
    assert coll.writes[-1][0][TOKEN] == attempted
    await assert_absent(events)
    assert await restore_after_restart(await open_bot(coll, restart=True)) == 0


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("old_id", [None, "expired"])
async def test_cancelled_join_does_not_adopt_the_old_gateway_event(mode, old_id):
    events, channel = await expire(mode)
    started = asyncio.Event()
    partial = SimpleNamespace(guild=events.guild, channel=channel, connected=False, session_id=None)

    async def pending(**kwargs):
        events.guild.voice_client = partial
        started.set()
        try:
            await asyncio.Future()
        finally:
            events.guild.voice_client = None

    channel.connect = AsyncMock(side_effect=pending)
    task = asyncio.create_task(join(events, channel, 200))
    try:
        await asyncio.wait_for(started.wait(), 3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    late = events.me.voice = state(channel, old_id)
    await events.cog.on_voice_state_update(events.me, state(None, old_id), late)
    await assert_absent(events)
    assert await restore_after_restart(await open_bot(events.db.coll, restart=True)) == 0

    events.me.voice = None
    client = install_client(events, channel, "fresh")
    assert "Entrei na call" in await join(events, channel, 201)
    pair = await check_connection(events, client)
    await events.deliver_exit(late)
    (await leave(events, 102)).channel.send.assert_not_awaited()
    assert events.db.get_tts_voice_session(GUILD) == pair
    client.disconnect.assert_not_awaited()


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("channel_id", [X, Y])
@pytest.mark.parametrize("phase", ["confirm", "reuse"])
async def test_gateway_disagrees_with_registered_client(mode, channel_id, phase):
    """O cliente local ainda é o novo, mas o gateway já mostra outro estado."""
    events, channel = await expire(mode)
    client = install_client(events, channel, "fresh")
    late = state(SimpleNamespace(id=channel_id), "expired")
    if phase == "confirm":
        async def change_gateway(*args, **kwargs):
            # A mesma consulta ocorre antes do registro e durante a confirmação.
            if events.guild.voice_client is client:
                events.me.voice = late
            return True

        with patch.object(events.cog, "_voice_should_self_deaf", change_gateway):
            assert "Entrei na call" not in await join(events, channel, 200)
        await assert_absent(events)
    else:
        assert "Entrei na call" in await join(events, channel, 200)
        pair = await check_connection(events, client)
        events.me.voice = late
        await events.cog.on_voice_state_update(events.me, state(None, "expired"), late)
        assert await events.cog._ensure_connected(events.guild, channel) is None
        assert events.db.get_tts_voice_session(GUILD) == pair
        events.me.voice = state(channel, "fresh")
        assert await check_connection(events, client) == pair
    client.disconnect.assert_not_awaited()


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("route", [(), (X,), (Y,), (Y, X)], ids=["alone", "x", "y", "yx"])
async def test_panel_rejoin_preserves_a_concurrent_writer(mode, route):
    events, channel = await expire(mode)
    other = Events(await open_bot(events.db.coll, restart=True))
    for index, target in enumerate(route):
        await other.enter(target, f"other-{index}")
    external = other.db.get_tts_voice_session(GUILD)
    await events.db.reload_guild_cache(GUILD)
    client = install_client(events, channel, "fresh")
    send = AsyncMock()
    await events.cog._join_from_panel(SimpleNamespace(
        guild=events.guild, id=200, user=SimpleNamespace(id=55, voice=state(channel, "member")),
        response=SimpleNamespace(send_message=send),
    ))
    assert events.guild.voice_client is client and client.connected
    if external:
        assert events.db.get_tts_voice_session(GUILD) == external
    else:
        assert "Entrei na call" in reply(send)
        await check_connection(events, client)
    (await leave(events, 102)).channel.send.assert_not_awaited()
    client.disconnect.assert_not_awaited()
    release_on_disconnect(events)
    await leave(events, 103)
    client.disconnect.assert_awaited_once()
    assert (await open_bot(events.db.coll, restart=True)).get_tts_voice_session(GUILD) == external


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("route", [(), (X,), (Y,), (Y, X)], ids=["alone", "x", "y", "yx"])
async def test_late_gateway_id_cannot_change_the_uuid_of_an_unidentified_client(mode, route):
    events, channel = await expire(mode)
    client = install_client(events, channel, None)
    assert "Entrei na call" in await join(events, channel, 200)
    original = await check_connection(events, client)

    other = Events(await open_bot(events.db.coll, restart=True))
    for index, target in enumerate(route):
        await other.enter(target, f"other-{index}")
    expected = other.db.get_tts_voice_session(GUILD)
    start = len(events.db.coll.writes)

    # A presença antiga chega ao cache antes de o novo cliente ter seu ID.
    events.me.voice = state(channel, "expired")
    await events.cog.on_voice_state_update(events.me, state(None, "expired"), events.me.voice)
    client.session_id = "fresh"
    events.me.voice = state(channel, "fresh")
    await events.cog.on_voice_state_update(events.me, state(None, "fresh"), events.me.voice)
    (await leave(events, 102)).channel.send.assert_not_awaited()
    assert len(events.db.coll.writes) == start
    assert (await open_bot(events.db.coll, restart=True)).get_tts_voice_session(GUILD) == expected

    release_on_disconnect(events)
    answer = reply((await leave(events, 103)).channel.send)
    client.disconnect.assert_awaited_once()
    assert events.db.coll.writes[-1][0][TOKEN] == original[1]
    assert ("Saí da call" in answer) == (not route)
    assert (await open_bot(events.db.coll, restart=True)).get_tts_voice_session(GUILD) == (
        expected if route else None
    )


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("winner", [None, X, Y], ids=["retry", "other-x", "other-y"])
async def test_reuse_requires_confirmation_after_an_uncertain_rejoin(mode, winner):
    events, channel = await expire(mode)
    client = install_client(events, channel, "fresh", notify=False)
    coll = events.db.coll
    coll.timeout = "before"
    assert "Entrei na call" not in await join(events, channel, 200)
    attempted = coll.writes[-1][1]["$set"][TOKEN]
    coll.timeout = "before"
    assert await events.cog._ensure_connected(events.guild, channel) is None
    assert coll.timeout is None and coll.writes[-1][1]["$set"][TOKEN] == attempted
    if winner:
        other = Events(await open_bot(coll, restart=True))
        await other.enter(winner, "other")
        expected = other.db.get_tts_voice_session(GUILD)
    else:
        coll.timeout = "before"
        expected = (X, attempted)
    assert "Entrei na call" not in await join(events, channel, 201)
    reused = await events.cog._ensure_connected(events.guild, channel)
    assert reused is (None if winner else client)
    assert (await open_bot(coll, restart=True)).get_tts_voice_session(GUILD) == expected
    channel.connect.assert_awaited_once()
    client.disconnect.assert_not_awaited()


@pytest.mark.parametrize("mode", ["boot", "runtime"])
async def test_unregistered_gateway_arrival_during_103_cannot_replace_a_remote_session(mode):
    events, channel = await expire(mode)
    client = install_client(events, channel, "fresh")
    assert "Entrei na call" in await join(events, channel, 200)
    original = await check_connection(events, client)
    coll = events.db.coll
    other = Events(await open_bot(coll, restart=True))
    await other.enter(Y, "other")
    expected = other.db.get_tts_voice_session(GUILD)
    start = len(coll.writes)

    async def disconnect(*, force):
        client.connected = False
        events.guild.voice_client = None
        events.me.voice = state(channel, "expired")
        await events.cog.on_voice_state_update(events.me, state(None, "expired"), events.me.voice)

    client.disconnect.side_effect = disconnect
    assert "Saí da call" not in reply((await leave(events, 103)).channel.send)
    client.disconnect.assert_awaited_once()
    assert (await open_bot(coll, restart=True)).get_tts_voice_session(GUILD) == expected
    (query, _, upsert), = coll.writes[start:]
    assert query[TOKEN] == original[1] and not upsert


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("sid", ["fresh", None], ids=["current", "late"])
async def test_gateway_during_confirmation_cannot_overwrite_the_remote_winner(mode, sid):
    events, channel = await expire(mode)
    client = install_client(events, channel, sid, notify=False)
    coll = events.db.coll
    other = Events(await open_bot(coll, restart=True))
    await other.enter(Y, "other")
    expected = other.db.get_tts_voice_session(GUILD)
    start = len(coll.writes)
    delivered = False

    async def deliver_during_check(*args, **kwargs):
        nonlocal delivered
        if not delivered and events.guild.voice_client is client:
            delivered = True
            arrival = sid or "expired"
            events.me.voice = state(channel, arrival)
            await events.cog.on_voice_state_update(events.me, state(None, arrival), events.me.voice)
        return True

    with patch.object(events.cog, "_voice_should_self_deaf", deliver_during_check):
        answer = await join(events, channel, 200)
    assert delivered
    assert (await open_bot(coll, restart=True)).get_tts_voice_session(GUILD) == expected
    assert "Entrei na call" not in answer
    assert await events.cog._ensure_connected(events.guild, channel) is None
    assert all(not upsert for _, _, upsert in coll.writes[start:])
    (await leave(events, 102)).channel.send.assert_not_awaited()
    client.disconnect.assert_not_awaited()
