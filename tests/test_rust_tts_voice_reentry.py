"""#32. Reentradas e efeitos tardios de uma restauração revogada por _leave."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from test_rust_tts_voice_leave_boot import restore_after_restart, startup
from test_rust_tts_voice_leave_confirmation import reply
from test_rust_tts_voice_leave_dispatch import check_reader, targets_original
from test_rust_tts_voice_leave_lifecycle import (
    assert_absent, leave, release_on_disconnect, running_queue,
)
from test_rust_tts_voice_session_events import Events, GUILD, X, Y, open_bot, state, voice


pytestmark = pytest.mark.asyncio


async def arrive(events, client):
    """O gateway pode anunciar a chegada antes do retorno de connect()."""
    events.guild.voice_client = client
    events.me.voice = state(client.channel, client.session_id)
    await events.cog.on_voice_state_update(events.me, state(None, client.session_id), events.me.voice)


@asynccontextmanager
async def opening(mode, identified):
    """Pausar exatamente após o registro do cliente, ainda sem sessão."""
    events, channel, _ = await startup()
    if mode == "runtime":
        await events.enter(X, "previous")
        events.cog._runtime_should_restore_voice = AsyncMock(return_value=True)
    registered, resume = asyncio.Event(), asyncio.Event()
    client = SimpleNamespace(
        guild=events.guild, channel=channel, connected=False, session_id=None, disconnect=AsyncMock(),
    )
    attempt = SimpleNamespace(
        events=events, client=client, resume=resume, after_arrival=AsyncMock(),
        original=events.db.get_tts_voice_session(GUILD),
    )

    async def connect(**kwargs):
        events.guild.voice_client = client
        registered.set()
        await resume.wait()
        client.session_id = "late" if identified else None
        client.connected = True
        await arrive(events, client)
        attempt.arrival = events.me.voice
        await attempt.after_arrival()
        return client

    channel.connect = AsyncMock(side_effect=connect)
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        if mode == "boot":
            task = asyncio.create_task(events.cog._restore_voice_sessions_after_ready())
        else:
            await events.deliver_exit(events.me.voice)
            task = events.cog._runtime_voice_restore_tasks[GUILD]
        attempt.task = task
        try:
            await asyncio.wait_for(registered.wait(), 3)
            assert events.me.voice is None and not client.connected
            yield attempt
        finally:
            resume.set()
            result, = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
            if isinstance(result, BaseException) and not task.cancelled():
                raise result
    channel.connect.assert_awaited_once()
    cog = events.cog
    for mapping in (cog._voice_restore_targets, cog._voice_restore_arrivals,
                    cog._voice_restore_reservations, cog._voice_disconnecting,
                    cog._runtime_voice_restore_tasks):
        assert GUILD not in mapping


async def revoke(attempt):
    """102 pode apagar o par original uma vez, mesmo com a conexão pendente."""
    events = attempt.events
    start = len(events.db.coll.writes)
    message = await asyncio.wait_for(leave(events, 102), 3)
    assert not attempt.task.done()
    check_reader(events.db, (0, None))
    (await leave(events, 102)).channel.send.assert_not_awaited()
    (query, _, upsert), = events.db.coll.writes[start:]
    assert targets_original(query, attempt.original) and not upsert
    attempt.client.disconnect.assert_not_awaited()
    return reply(message.channel.send)


async def check_winner(attempt, winner):
    events = attempt.events
    assert events.guild.voice_client is winner and winner.connected
    winner.disconnect.assert_not_awaited()
    expected = deepcopy(events.db.coll.guild)
    current = events.db.get_tts_voice_session(GUILD)
    assert current and current[0] == winner.channel.id and current[1] != attempt.original[1]
    await events.assert_current(winner.channel.id, expected)
    start = len(events.db.coll.writes)
    # Uma atualização e uma saída antigas não devem reassumir a nova fila.
    await events.cog.on_voice_state_update(events.me, attempt.arrival, attempt.arrival)
    await events.deliver_exit(attempt.arrival)
    async with running_queue(events, pending=True) as (queue, worker):
        generation = queue.generation
        (await leave(events, 102)).channel.send.assert_not_awaited()
        assert not worker.done() and queue.queue.qsize() == 1 and queue.generation == generation
        assert len(events.db.coll.writes) == start
        await events.assert_current(winner.channel.id, expected)
        release_on_disconnect(events)
        assert "Saí da call" in reply((await leave(events, 103)).channel.send)
        (await leave(events, 103)).channel.send.assert_not_awaited()
        winner.disconnect.assert_awaited_once()
        assert worker.cancelled() and queue.queue.empty()
    (query, _, upsert), = events.db.coll.writes[start:]
    assert targets_original(query, current) and not upsert
    await assert_absent(events)


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("identified", [True, False], ids=["gateway", "no-id"])
@pytest.mark.parametrize("route", [(X,), (Y,), (Y, X)], ids=["x", "y", "y-x"])
@pytest.mark.parametrize("stage", ["connect", "disconnect"])
async def test_replacement_of_revoked_client(mode, identified, route, stage):
    replacements = []
    async with opening(mode, identified) as attempt:
        events, old = attempt.events, attempt.client
        response = await revoke(attempt)

        async def replace():
            for index, target in enumerate(route):
                channel = old.channel if target == X else SimpleNamespace(id=Y, members=[SimpleNamespace(bot=False)])
                new = SimpleNamespace(
                    guild=events.guild, channel=channel, connected=True, disconnect=AsyncMock(),
                    session_id=f"winner-{index}" if identified else None,
                )
                replacements.append(new)
                await arrive(events, new)

        async def disconnect(*, force):
            old.connected = False
            events.guild.voice_client = events.me.voice = None
            await replace()

        if stage == "connect":
            attempt.after_arrival.side_effect = replace
        else:
            old.disconnect.side_effect = disconnect
    assert not attempt.task.cancelled()
    assert old.disconnect.await_count == int(stage == "disconnect")
    assert len(replacements) == len(route)
    for client in replacements:
        client.disconnect.assert_not_awaited()
    await check_winner(attempt, replacements[-1])
    assert "confirmar" in response and "Saí da call" not in response


@pytest.mark.parametrize("mode", ["boot", "runtime"])
async def test_same_client_with_a_new_gateway_session(mode):
    async with opening(mode, True) as attempt:
        response = await revoke(attempt)

        async def change_identity():
            attempt.client.session_id = "new-gateway-session"
            await arrive(attempt.events, attempt.client)

        attempt.after_arrival.side_effect = change_identity
    await check_winner(attempt, attempt.client)
    assert "Saí da call" not in response


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("identified", [True, False], ids=["gateway", "no-id"])
@pytest.mark.parametrize("fault", ["before", "after", "silent", "cancel"])
async def test_unconfirmed_exit_does_not_readopt_the_late_session(mode, identified, fault):
    async with opening(mode, identified) as attempt:
        events, client = attempt.events, attempt.client
        response = await revoke(attempt)
        started = asyncio.Event()

        async def disconnect(*, force):
            started.set()
            if fault == "cancel":
                await asyncio.Future()
            if fault == "before":
                raise TimeoutError("antes do efeito")
            client.connected = False
            events.guild.voice_client = None
            if fault == "after":
                events.me.voice = None
                raise TimeoutError("depois do efeito")
            # Silêncio do gateway, mesmo após a remoção do registro local.

        client.disconnect.side_effect = disconnect
        if fault == "cancel":
            attempt.resume.set()
            await asyncio.wait_for(started.wait(), 3)
            attempt.task.cancel()

    assert attempt.task.cancelled() == (fault == "cancel")
    client.disconnect.assert_awaited_once()
    start = len(events.db.coll.writes)
    if events.me.voice is not None:
        for before in (state(None, client.session_id), events.me.voice):
            await events.cog.on_voice_state_update(events.me, before, events.me.voice)
    if fault in ("before", "cancel"):
        # O caminho de reutilização não pode devolver ao TTS uma sessão revogada.
        assert client.connected and events.guild.voice_client is client
        assert await events.cog._ensure_connected(events.guild, client.channel) is None
    (await leave(events, 102)).channel.send.assert_not_awaited()
    client.disconnect.assert_awaited_once()
    events.guild.change_voice_state.assert_not_awaited()
    assert len(events.db.coll.writes) == start
    await assert_absent(events)
    assert await restore_after_restart(await open_bot(events.db.coll, restart=True)) == 0

    async def release(*, channel):
        assert channel is None
        events.me.voice = None

    if events.guild.voice_client is client:
        release_on_disconnect(events)
    events.guild.change_voice_state.side_effect = release
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        final = reply((await leave(events, 103)).channel.send)
        (await leave(events, 103)).channel.send.assert_not_awaited()
    if fault == "silent" and not identified:
        # Sem cliente nem identidade, o canal sozinho não autoriza uma saída.
        assert "Saí da call" not in final and events.me.voice is not None
    else:
        assert "Saí da call" in final and events.me.voice is None
    assert events.guild.change_voice_state.await_count == int(fault == "silent" and identified)
    assert client.disconnect.await_count == 1 + int(fault in ("before", "cancel"))
    await assert_absent(events)
    assert "confirmar" in response and "Saí da call" not in response


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("client_has_id", [True, False])
async def test_another_client_with_the_same_revoked_gateway_id_stays_blocked(mode, client_has_id):
    async with opening(mode, True) as attempt:
        events, old = attempt.events, attempt.client
        first = await revoke(attempt)

        async def unregister(*, force):
            old.connected = False
            events.guild.voice_client = None

        old.disconnect.side_effect = unregister
    old.disconnect.assert_awaited_once()
    other = SimpleNamespace(
        guild=events.guild, channel=old.channel, connected=True, disconnect=AsyncMock(),
        session_id=old.session_id if client_has_id else None,
    )
    events.guild.voice_client = other
    await events.cog.on_voice_state_update(events.me, state(None, old.session_id), events.me.voice)
    await assert_absent(events)
    assert await events.cog._ensure_connected(events.guild, other.channel) is None
    assert await restore_after_restart(await open_bot(events.db.coll, restart=True)) == 0
    (await leave(events, 102)).channel.send.assert_not_awaited()
    other.disconnect.assert_not_awaited()
    # O mesmo objeto agora recebe uma identidade de gateway realmente nova.
    other.session_id = "new-session"
    await arrive(events, other)
    await check_winner(attempt, other)
    assert "Saí da call" not in first


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("identified", [True, False], ids=["gateway", "no-id"])
@pytest.mark.parametrize("route", [(X,), (Y,), (Y, X)], ids=["x", "y", "y-x"])
async def test_new_command_cannot_take_the_uuid_of_another_instance(mode, identified, route):
    async with opening(mode, identified) as attempt:
        events = attempt.events
        first = await revoke(attempt)
        attempt.client.disconnect.side_effect = TimeoutError("ainda no canal")
        remote = Events(await open_bot(events.db.coll, restart=True))
        for index, channel in enumerate(route):
            await remote.enter(channel, f"peer-{index}" if identified else None)
        winner = deepcopy(events.db.coll.guild)
        await events.db.reload_guild_cache(GUILD)
        start = len(events.db.coll.writes)
    # A sessão revogada continua ativa, embora o cache já mostre a vencedora.
    await events.cog.on_voice_state_update(events.me, attempt.arrival, attempt.arrival)
    (await leave(events, 102)).channel.send.assert_not_awaited()
    attempt.client.disconnect.assert_awaited_once()
    release_on_disconnect(events)
    second = reply((await leave(events, 103)).channel.send)
    assert attempt.client.disconnect.await_count == 2
    assert events.guild.voice_client is events.me.voice is None
    remote.guild.voice_client.disconnect.assert_not_awaited()
    for query, _, upsert in events.db.coll.writes[start:]:
        assert not upsert and targets_original(query, attempt.original)
    await events.assert_current(route[-1], winner)
    assert "Saí da call" not in first and "Saí da call" not in second


@pytest.mark.parametrize("mode", ["boot", "runtime"])
async def test_two_commands_do_not_send_parallel_disconnects(mode):
    async with opening(mode, True) as attempt:
        events, client = attempt.events, attempt.client
        first = await revoke(attempt)
        started, finish = asyncio.Event(), asyncio.Event()
        release = release_on_disconnect(events).disconnect.side_effect

        async def slow(*, force):
            if client.disconnect.await_count == 1:
                started.set()
                await finish.wait()
            await release(force=force)

        client.disconnect.side_effect = slow
        attempt.resume.set()
        try:
            await asyncio.wait_for(started.wait(), 3)
            (await leave(events, 102)).channel.send.assert_not_awaited()
            second = reply((await asyncio.wait_for(leave(events, 103), 3)).channel.send)
        finally:
            finish.set()
    client.disconnect.assert_awaited_once()
    events.guild.change_voice_state.assert_not_awaited()
    assert "Saí da call" not in first and "Saí da call" not in second
    await assert_absent(events)


@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("cleanup", ["guild", "unload"])
async def test_cancellation_during_connect_cannot_readopt_or_leak_state(mode, cleanup):
    async with opening(mode, True) as attempt:
        events, client = attempt.events, attempt.client
        answer = await revoke(attempt)
        attempt.task.cancel()
    assert attempt.task.cancelled()
    # Mesmo cancelado, o transporte ainda pode ter chegado ao gateway.
    client.session_id, client.connected = "late", True
    await arrive(events, client)
    await events.cog.on_voice_state_update(events.me, events.me.voice, events.me.voice)
    (await leave(events, 102)).channel.send.assert_not_awaited()
    await assert_absent(events)
    assert await restore_after_restart(await open_bot(events.db.coll, restart=True)) == 0
    assert "Saí da call" not in answer
    cog = events.cog
    if cleanup == "guild":
        await cog.on_guild_remove(events.guild)
    else:
        cog.cog_unload()
    for mapping in (cog._voice_leave_commands, cog._voice_bindings, cog._pending_voice_exits,
                    cog._voice_restore_origins, cog._voice_restore_targets, cog._voice_restore_arrivals,
                    cog._voice_restore_reservations, cog._voice_disconnecting,
                    cog._runtime_voice_restore_tasks, getattr(cog, "_revoked_voice_restores", {})):
        assert GUILD not in mapping
