"""Rodada 7. Entregar 102 com a fila ou a publicação da restauração em andamento."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from test_rust_tts_voice_leave_boot import restore_after_restart, startup
from test_rust_tts_voice_leave_confirmation import reply
from test_rust_tts_voice_leave_lifecycle import leave, release_on_disconnect
from test_rust_tts_voice_session_events import Events, GUILD, X, Y, open_bot, state, voice


pytestmark = pytest.mark.asyncio


async def prepare_restore(mode):
    events, channel, _ = await startup()
    if mode == "runtime":
        await events.enter(X, "original")
        events.cog._runtime_should_restore_voice = AsyncMock(return_value=True)
    return events, channel


async def start_restore(events, mode):
    if mode == "boot":
        return asyncio.create_task(events.cog._restore_voice_sessions_after_ready())
    await events.deliver_exit(events.me.voice)
    return events.cog._runtime_voice_restore_tasks[GUILD]


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("gateway_id", ["late", None])
@pytest.mark.parametrize("outcome", ["ok", "timeout", "local-x", "remote-x", "remote-y"])
async def test_connect_finishes_while_leave_waits_for_queue(mode, gateway_id, outcome):
    events, channel = await prepare_restore(mode)
    cog = events.cog
    original = events.db.get_tts_voice_session(GUILD)
    client = SimpleNamespace(
        guild=events.guild, channel=channel, connected=False, session_id=None, disconnect=AsyncMock(),
    )
    present, resume = asyncio.Event(), asyncio.Event()
    clear = cog._clear_queue_only
    winner = None

    async def connect(**kwargs):
        events.guild.voice_client = client
        present.set()
        await resume.wait()
        client.session_id = gateway_id
        client.connected = True
        events.me.voice = state(channel, gateway_id)
        release_on_disconnect(events)
        if outcome == "timeout":
            client.disconnect.side_effect = TimeoutError("sem efeito")
        await cog.on_voice_state_update(events.me, state(None, gateway_id), events.me.voice)
        return client

    async def clear_while_connecting(*args, **kwargs):
        nonlocal winner
        assert GUILD not in cog._voice_restore_reservations
        resume.set()
        await asyncio.wait_for(restore, 3)
        if outcome == "local-x":
            await events.enter(X, "winner")
            winner = events.db.get_tts_voice_session(GUILD)
        elif outcome.startswith("remote"):
            remote = Events(await open_bot(events.db.coll, restart=True))
            await remote.enter(X if outcome == "remote-x" else Y, "other-process")
            winner = remote.db.get_tts_voice_session(GUILD)
        return await clear(*args, **kwargs)

    channel.connect = AsyncMock(side_effect=connect)
    with (
        patch.object(cog, "_clear_queue_only", clear_while_connecting),
        patch.object(voice.asyncio, "sleep", new=AsyncMock()),
    ):
        restore = await start_restore(events, mode)
        try:
            await asyncio.wait_for(present.wait(), 3)
            answer = reply((await asyncio.wait_for(leave(events, 102), 5)).channel.send)
        finally:
            resume.set()
            await asyncio.wait_for(restore, 3)

    channel.connect.assert_awaited_once()
    if events.me.voice and events.guild.voice_client is client:
        await cog.on_voice_state_update(events.me, state(channel, gateway_id), events.me.voice)
    (await leave(events, 102)).channel.send.assert_not_awaited()
    fresh = await open_bot(events.db.coll, restart=True)
    assert fresh.get_tts_voice_session(GUILD) == winner
    if winner is None:
        assert await restore_after_restart(fresh) == 0
    else:
        assert winner != original
    if outcome == "local-x":
        assert events.me.voice.session_id == "winner"
        events.guild.voice_client.disconnect.assert_not_awaited()
    else:
        client.disconnect.assert_awaited_once()
        assert client.connected == (outcome == "timeout")
    if outcome != "ok":
        assert "Saí da call" not in answer


@pytest.mark.parametrize("fault", [None, "before", "after"])
async def test_leave_while_listener_publishes_new_uuid(fault):
    events, channel, _ = await startup()
    coll = events.db.coll
    writing, leaving = asyncio.Event(), asyncio.Event()
    update = coll.update_one
    clear = events.cog._clear_queue_only
    client = SimpleNamespace(
        guild=events.guild, channel=channel, connected=True, session_id="late", disconnect=AsyncMock(),
    )

    async def publish(*args, **kwargs):
        if not writing.is_set():
            # O vínculo local tem o UUID novo. O banco ainda guarda o original.
            writing.set()
            await asyncio.wait_for(leaving.wait(), 3)
        return await update(*args, **kwargs)

    async def signal_leave(*args, **kwargs):
        leaving.set()
        return await clear(*args, **kwargs)

    async def connect(**kwargs):
        events.guild.voice_client = client
        events.me.voice = state(channel, "late")
        release_on_disconnect(events)
        coll.timeout = fault
        await events.cog.on_voice_state_update(events.me, state(None, "late"), events.me.voice)
        return client

    channel.connect = AsyncMock(side_effect=connect)
    with patch.object(coll, "update_one", publish), patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        restore = asyncio.create_task(events.cog._restore_voice_sessions_after_ready())
        try:
            await asyncio.wait_for(writing.wait(), 3)
            with patch.object(events.cog, "_clear_queue_only", signal_leave):
                message = await asyncio.wait_for(leave(events, 102), 5)
        finally:
            leaving.set()
            await asyncio.wait_for(restore, 3)
    message.channel.send.assert_awaited_once()
    channel.connect.assert_awaited_once()
    client.disconnect.assert_awaited_once()
    fresh = await open_bot(coll, restart=True)
    assert fresh.get_tts_voice_session(GUILD) is None
    assert await restore_after_restart(fresh) == 0
    (await leave(events, 102)).channel.send.assert_not_awaited()


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("outcome", ["late", "no-id", "timeout", "cancelled", "new-id", "new-client"])
async def test_first_gateway_event_after_local_cleanup(mode, outcome):
    """A remoção do cliente pode preceder a primeira presença vista pelo cog."""
    events, channel = await prepare_restore(mode)
    client = SimpleNamespace(
        guild=events.guild, channel=channel, connected=False, session_id=None, disconnect=AsyncMock(),
    )
    answers = []

    async def disconnect(*, force):
        client.connected = False
        events.guild.voice_client = None

    async def connect(**kwargs):
        events.guild.voice_client = client
        answers.append(reply((await leave(events, 102)).channel.send))
        client.session_id = None if outcome == "no-id" else "late"
        if outcome in ("timeout", "cancelled"):
            events.guild.voice_client = None
            if outcome == "timeout":
                raise TimeoutError("sem resposta à conexão")
            raise asyncio.CancelledError
        client.connected = True
        return client

    channel.connect = AsyncMock(side_effect=connect)
    client.disconnect.side_effect = disconnect
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        restore = await start_restore(events, mode)
        if outcome == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(restore, 3)
        else:
            await asyncio.wait_for(restore, 3)
    channel.connect.assert_awaited_once()
    assert client.disconnect.await_count == int(outcome not in ("timeout", "cancelled"))
    assert events.me.voice is events.guild.voice_client is None
    assert events.db.get_tts_voice_session(GUILD) is None
    if outcome == "new-client":
        await events.enter(X, None)
    else:
        sid = "winner" if outcome == "new-id" else client.session_id
        events.me.voice = state(channel, sid)
        await events.cog.on_voice_state_update(events.me, state(None, sid), events.me.voice)
    (await leave(events, 102)).channel.send.assert_not_awaited()
    fresh = await open_bot(events.db.coll, restart=True)
    if outcome.startswith("new"):
        assert fresh.get_tts_voice_channel_id(GUILD) == X
    else:
        assert fresh.get_tts_voice_session(GUILD) is None
        assert await restore_after_restart(fresh) == 0
    (answer,) = answers
    assert "Saí da call" not in answer and "confirmar" in answer


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize("replacement_id", ["late", "new", None])
async def test_client_replaced_before_connect_returns(mode, registered, replacement_id):
    """O gateway pode entregar a sessão antiga a outro objeto antes do retorno."""
    events, channel = await prepare_restore(mode)
    old = SimpleNamespace(
        guild=events.guild, channel=channel, connected=False, session_id=None, disconnect=AsyncMock(),
    )
    new = SimpleNamespace(
        guild=events.guild, channel=channel, connected=True, session_id=replacement_id, disconnect=AsyncMock(),
    )
    answers = []

    async def connect(**kwargs):
        if registered:
            events.guild.voice_client = old
        answers.append(reply((await leave(events, 102)).channel.send))
        old.session_id = "late"
        events.guild.voice_client = new
        events.me.voice = state(channel, replacement_id)
        await events.cog.on_voice_state_update(events.me, state(None, replacement_id), events.me.voice)
        return old

    channel.connect = AsyncMock(side_effect=connect)
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        restore = await start_restore(events, mode)
        await asyncio.wait_for(restore, 3)
    channel.connect.assert_awaited_once()
    (await leave(events, 102)).channel.send.assert_not_awaited()
    old.disconnect.assert_not_awaited()
    new.disconnect.assert_not_awaited()
    assert events.guild.voice_client is new
    await events.cog.on_voice_state_update(events.me, events.me.voice, events.me.voice)
    fresh = await open_bot(events.db.coll, restart=True)
    if replacement_id == "late":
        assert fresh.get_tts_voice_session(GUILD) is None
        assert await restore_after_restart(fresh) == 0
    else:
        assert fresh.get_tts_voice_channel_id(GUILD) == X
    (answer,) = answers
    assert "confirmar" in answer and "Saí da call" not in answer


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("revoked", [False, True], ids=["healthy", "revoked"])
async def test_restore_does_not_hold_connect_lock(mode, revoked):
    events, channel = await prepare_restore(mode)
    cog = events.cog
    lock = cog._get_voice_connect_lock(GUILD)
    client = SimpleNamespace(guild=events.guild, channel=channel, connected=False, session_id=None)
    started, resumed, joining = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observed = []

    async def disconnect(*, force):
        observed.append(("disconnect", lock.locked()))
        raise TimeoutError("sem efeito")

    async def connect(**kwargs):
        events.guild.voice_client = client
        observed.append(("connect", lock.locked()))
        started.set()
        await resumed.wait()
        client.session_id, client.connected = "late", True
        events.me.voice = state(channel, client.session_id)
        return client

    async def ordinary_join():
        joining.set()
        return await cog._ensure_connected(events.guild, channel)

    client.disconnect = AsyncMock(side_effect=disconnect)
    channel.connect = AsyncMock(side_effect=connect)
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        restoring = await start_restore(events, mode)
        await asyncio.wait_for(started.wait(), 3)
        other = asyncio.create_task(ordinary_join())
        try:
            await asyncio.wait_for(joining.wait(), 3)
            assert not other.done()
            observed.append(("waiting", lock.locked()))
            if revoked:
                await asyncio.wait_for(leave(events, 102), 3)
        finally:
            resumed.set()
            _, result = await asyncio.wait_for(asyncio.gather(restoring, other), 3)
    channel.connect.assert_awaited_once()
    assert client.disconnect.await_count == int(revoked)
    assert result is (None if revoked else client)
    assert events.db.get_tts_voice_channel_id(GUILD) == (0 if revoked else X)
    assert GUILD not in cog._voice_restore_targets
    assert observed == [("connect", False), ("waiting", False)] + ([("disconnect", False)] if revoked else [])
