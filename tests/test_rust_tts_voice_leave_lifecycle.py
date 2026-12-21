"""Uma saída repetida não adquire a fila nem a conexão da próxima entrada."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import gc
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
import weakref

import pytest

from test_rust_tts_guild_writes import Collection, GUILD, open_bot, seven
from test_rust_tts_voice_session_events import Events, X, Y, connected, state, voice
from cogs.tts.prefix import dispatch_prefix_control_command, match_prefix_control_command


pytestmark = pytest.mark.asyncio
CHANNEL, TOKEN = "tts_voice_channel_id", "tts_voice_session_id"


async def leave(events, message_id):
    # Uma reentrega é outro objeto Discord com o mesmo ID.
    message = SimpleNamespace(id=message_id, guild=events.guild, content="_leave",
                              channel=SimpleNamespace(send=AsyncMock()))
    command = match_prefix_control_command(message.content, "_")
    assert command.kind == "leave"
    assert await dispatch_prefix_control_command(events.cog, message, command)
    return message


def release_on_disconnect(events):
    client = events.guild.voice_client

    async def disconnect(*, force):
        client.connected = False
        if events.guild.voice_client is client:
            events.guild.voice_client = events.me.voice = None

    client.disconnect.side_effect = disconnect
    return client


@asynccontextmanager
async def running_queue(events, *, pending=False):
    """Executar a tarefa real, bloqueando a retirada antes da síntese."""
    cog = events.cog
    current = cog._get_state(GUILD)
    waiting = asyncio.Event()

    async def wait_for_item():
        waiting.set()
        await asyncio.Future()

    with patch.object(current.queue, "get", wait_for_item):
        cog._ensure_worker(GUILD)
        task = current.worker_task
        try:
            await asyncio.wait_for(waiting.wait(), timeout=2)
            if pending:
                channel_id = events.guild.voice_client.channel.id
                item = voice.QueueItem(GUILD, channel_id, 41, "fala seguinte", "gtts", "", "pt", "+0%", "+0Hz")
                assert await cog._enqueue_tts_item(GUILD, item) == (True, 0, False)
            yield current, task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def assert_absent(events):
    assert events.db.coll.guild[CHANNEL] == 0
    assert TOKEN not in events.db.coll.guild
    restart = await open_bot(events.db.coll, restart=True)
    assert restart.get_tts_voice_session(GUILD) is None
    assert not restart.iter_tts_voice_channel_ids()


async def replay_then_leave(events, previous_id, next_id):
    """A conexão vencedora é local. Proteger inclusive o trabalho ainda pendente."""
    client = release_on_disconnect(events)
    expected = deepcopy(events.db.coll.guild)
    start = len(events.db.coll.writes)
    async with running_queue(events, pending=True) as (current, worker):
        generation = current.generation
        await leave(events, previous_id)
        client.disconnect.assert_not_awaited()
        assert events.guild.voice_client is client
        assert current.worker_task is worker and not worker.done()
        assert current.generation == generation and current.queue.qsize() == 1
        assert all(q.get(TOKEN) != expected[TOKEN] for q, _, _ in events.db.coll.writes[start:])
        await events.assert_current(client.channel.id, expected)
        await leave(events, next_id)
        client.disconnect.assert_awaited_once()
        assert worker.cancelled() and current.queue.empty()
        assert events.db.coll.writes[-1][0][TOKEN] == expected[TOKEN]
        await assert_absent(events)


@pytest.mark.parametrize("path", [(X,), (Y,), (Y, X)], ids=["x", "y", "y-x"])
@pytest.mark.parametrize("reload_first", [False, True], ids=["event-first", "reload-first"])
@pytest.mark.parametrize("lost", [False, True], ids=["ack", "lost"])
async def test_local_rejoin_replay_then_distinct_leave(path, reload_first, lost):
    events = await connected()
    original = events.me.voice
    previous = events.db.get_tts_voice_session(GUILD)
    first = release_on_disconnect(events)
    async with running_queue(events) as (_, task):
        events.db.coll.timeout = "after" if lost else None
        await leave(events, 101)
        assert events.db.coll.timeout is None
        first.disconnect.assert_awaited_once()
        assert task.cancelled()
        await assert_absent(events)

    for index, channel in enumerate(path):
        await events.enter(channel, f"local-{index}")
    assert events.db.get_tts_voice_session(GUILD)[1] != previous[1]
    if reload_first:
        await events.db.reload_guild_cache(GUILD)
    await events.deliver_exit(original)
    if not reload_first:
        await events.db.reload_guild_cache(GUILD)
    await replay_then_leave(events, 101, 102)


@pytest.mark.parametrize("phase", ["disconnect", "before-write", "after-write"])
@pytest.mark.parametrize("new_owner", ["none", "remote", "local"])
async def test_cancelled_leave_retries_original_identity(phase, new_owner):
    events = await connected()
    client = release_on_disconnect(events)
    original = events.db.get_tts_voice_session(GUILD)
    coll = events.db.coll
    write = coll.update_one
    release = client.disconnect.side_effect
    reached = asyncio.Event()

    async def block():
        reached.set()
        await asyncio.Future()

    async def disconnect(*, force):
        await release(force=force)
        if phase == "disconnect":
            await block()

    async def save(*args, **kwargs):
        if phase == "before-write":
            await block()
        result = await write(*args, **kwargs)
        if phase == "after-write":
            await block()
        return result

    client.disconnect.side_effect = disconnect
    with patch.object(coll, "update_one", save):
        command = asyncio.create_task(leave(events, 201))
        try:
            await asyncio.wait_for(reached.wait(), timeout=2)
        finally:
            command.cancel()
            await asyncio.gather(command, return_exceptions=True)
    assert command.cancelled()
    assert coll.guild[CHANNEL] == (0 if phase == "after-write" else X)
    if new_owner == "local":
        await events.enter(X, "new-local")
        await replay_then_leave(events, 201, 202)
        return
    if new_owner == "remote":
        other = Events(await open_bot(coll, restart=True))
        await other.enter(X, "new-remote")
        expected = deepcopy(coll.guild)
    await events.db.reload_guild_cache(GUILD)
    start = len(coll.writes)
    await leave(events, 201)
    assert all(q.get(TOKEN) == original[1] for q, _, _ in coll.writes[start:])
    if new_owner == "remote":
        await events.assert_current(X, expected)
    else:
        await assert_absent(events)


@pytest.mark.parametrize("typed", ["missing", "legacy-channel", "zero"])
async def test_restore_legacy_then_leave_does_not_resurrect_it(typed):
    coll = Collection()
    coll.docs.append({"guild_id": GUILD, CHANNEL: X})
    if typed != "missing":
        coll.guild[CHANNEL] = X if typed == "legacy-channel" else 0
    events = Events(await open_bot(coll, restart=True))
    events.cog._voice_auto_restore_enabled = True
    events.cog._diagnose_voice_connect_precheck = lambda *_: None
    events.cog._schedule_voice_failure_report = Mock()
    channel = Mock(spec=voice.discord.VoiceChannel, id=X, members=[SimpleNamespace(bot=False)])
    events.guild.get_channel = lambda _: channel

    async def connect(**kwargs):
        events.me.voice = state(channel, "restored")
        events.guild.voice_client = SimpleNamespace(
            channel=channel, guild=events.guild, session_id="restored", connected=True,
            disconnect=AsyncMock(),
        )
        return events.guild.voice_client

    channel.connect = AsyncMock(side_effect=connect)
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        await events.cog._restore_voice_sessions_after_ready()
    if typed == "zero":
        channel.connect.assert_not_awaited()
        assert not coll.writes
    else:
        channel.connect.assert_awaited_once()
        assert events.db.get_tts_voice_session(GUILD)[1]
        client = release_on_disconnect(events)
        await leave(events, 301)
        client.disconnect.assert_awaited_once()
    await assert_absent(events)
    assert coll.docs[-1] == {"guild_id": GUILD, CHANNEL: X}


async def test_older_message_after_two_successful_leaves_and_guild_cleanup():
    events = await connected()
    for message_id in (401, 402):
        release_on_disconnect(events)
        await leave(events, message_id)
        await assert_absent(events)
        await events.enter(X, f"after-{message_id}")
    await replay_then_leave(events, 401, 403)
    assert GUILD not in events.cog._voice_bindings
    assert events.cog._voice_leave_commands[GUILD].message_id == 403
    events.cog._cleanup_guild_runtime_state(GUILD)
    assert GUILD not in events.cog._voice_leave_commands


async def test_both_disconnect_attempts_failed_retry_still_live_session():
    events = await connected()
    original = events.db.get_tts_voice_session(GUILD)
    client = events.guild.voice_client
    client.disconnect.side_effect = TimeoutError("cliente indisponível")
    events.guild.change_voice_state.side_effect = TimeoutError("gateway indisponível")
    message = await leave(events, 501)
    client.disconnect.assert_awaited_once()
    events.guild.change_voice_state.assert_awaited_once_with(channel=None)
    assert client.connected and events.guild.voice_client is client
    assert events.db.get_tts_voice_session(GUILD) == original
    message.channel.send.assert_awaited_once()
    assert "Não consegui confirmar" in message.channel.send.await_args.args[0]
    await events.cog.on_voice_state_update(events.me, state(None, "first"), events.me.voice)
    assert events.db.get_tts_voice_session(GUILD) == original

    release_on_disconnect(events)
    await leave(events, 501)
    assert client.disconnect.await_count == 2 and not client.connected
    assert events.db.coll.writes[-1][0][TOKEN] == original[1]
    await assert_absent(events)


async def test_failed_gateway_exits_are_bounded_and_release_clients():
    class Client(SimpleNamespace):
        pass

    events = Events(await open_bot(Collection()))
    cog, db = events.cog, events.db
    clients = []
    with patch.object(voice, "_VOICE_EXIT_RETRY_LIMIT", 3, create=True):
        for index in range(6):
            gid = GUILD + 10 + index
            db.coll.docs.append(seven(gid))
            await db.reload_guild_cache(gid)
            events.guild.id = gid
            channel = SimpleNamespace(id=X, members=[SimpleNamespace(bot=False)])
            gateway_id = f"gateway-{index}"
            events.guild.voice_client = Client(channel=channel, connected=True, session_id=gateway_id)
            clients.append(weakref.ref(events.guild.voice_client))
            before = events.me.voice = state(channel, gateway_id)
            await cog.on_voice_state_update(events.me, state(None, gateway_id), before)
            assert db.get_tts_voice_session(gid)[1]
            db.coll.timeout = "before"
            await events.deliver_exit(before)
            assert db.coll.timeout is None
        gc.collect()
        assert not any(ref() for ref in clients)
        assert not cog._voice_bindings
        assert len(cog._pending_voice_exits) == 3
        await events.deliver_exit(before)
        assert db.get_tts_voice_session(gid) is None
        assert gid not in cog._pending_voice_exits


async def test_replay_during_disconnect_cannot_cancel_recreated_queue():
    events = await connected()
    first = events.guild.voice_client
    started, finish = asyncio.Event(), asyncio.Event()

    async def interleave(*, force):
        first.connected = False
        started.set()
        await finish.wait()

    first.disconnect.side_effect = interleave
    previous = asyncio.create_task(leave(events, 601))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        await events.enter(X, "new")
        other = release_on_disconnect(events)
        expected = deepcopy(events.db.coll.guild)
        async with running_queue(events, pending=True) as (current, worker):
            duplicate = await leave(events, 601)
            other.disconnect.assert_not_awaited()
            duplicate.channel.send.assert_not_awaited()
            finish.set()
            await previous
            first.disconnect.assert_awaited_once()
            assert current.queue.qsize() == 1 and not worker.done()
            await events.assert_current(X, expected)
            await leave(events, 602)
            other.disconnect.assert_awaited_once()
            await assert_absent(events)
    finally:
        finish.set()
        await previous


async def test_expired_retry_releases_original_pair_but_blocks_replay():
    events = await connected()
    release_on_disconnect(events)
    events.db.coll.timeout = "after"
    with patch.object(voice, "_VOICE_LEAVE_RETRY_SECONDS", 0, create=True):
        await leave(events, 701)
        # Passar pelo ciclo de execução dos dois temporizadores vencidos.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert not getattr(events.cog, "_pending_voice_exits", {})
    command = getattr(events.cog, "_voice_leave_commands", {}).get(GUILD)
    assert command is None or (command.retry is None and command.expiry is None)
    await events.enter(X, "after-timeout")
    await replay_then_leave(events, 701, 702)


async def test_panel_failure_preserves_connection_and_releases_timers_on_unload():
    events = await connected()
    cog = events.cog
    original = events.db.get_tts_voice_session(GUILD)
    client = events.guild.voice_client
    client.disconnect.side_effect = TimeoutError()
    events.guild.change_voice_state.side_effect = TimeoutError()
    panel = SimpleNamespace(
        id=801, guild=events.guild, user=SimpleNamespace(voice=events.me.voice),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    await cog._leave_from_panel(panel)
    assert events.db.get_tts_voice_session(GUILD) == original
    panel.response.send_message.assert_awaited_once()
    assert "não confirmada" in panel.response.send_message.await_args.kwargs["embed"].title
    release_on_disconnect(events)
    events.db.coll.timeout = "after"
    await cog._leave_from_panel(panel)
    await assert_absent(events)
    command_timer = cog._voice_leave_commands[GUILD].expiry
    gateway_timer = cog._pending_voice_exits[GUILD].expiry
    cog.cog_unload()
    assert command_timer.cancelled() and gateway_timer.cancelled()
    assert not cog._voice_leave_commands and not cog._pending_voice_exits


@pytest.mark.parametrize("change", ["client", "session", "gateway"])
async def test_retry_before_new_connection_listener_preserves_queue(change):
    events = await connected()
    client = events.guild.voice_client
    original = events.db.get_tts_voice_session(GUILD)
    client.disconnect.side_effect = TimeoutError()
    events.guild.change_voice_state.side_effect = TimeoutError()
    await leave(events, 901)

    # O estado do Discord pode mudar antes de o listener atualizar o vínculo.
    if change == "client":
        client = events.guild.voice_client = SimpleNamespace(
            guild=events.guild, channel=client.channel, connected=True, session_id="first",
        )
    elif change == "session":
        client.session_id = "second"
    else:
        events.me.voice = state(client.channel, "second")
    client.disconnect = AsyncMock()
    async with running_queue(events, pending=True) as (current, worker):
        await leave(events, 901)
        client.disconnect.assert_not_awaited()
        assert current.queue.qsize() == 1 and not worker.done()
        client.session_id = "second"
        events.me.voice = state(client.channel, "second")
        await events.cog.on_voice_state_update(events.me, state(None, "second"), events.me.voice)
        winner = events.db.get_tts_voice_session(GUILD)
        assert winner[0] == X and winner[1] and winner != original
        release_on_disconnect(events)
        await leave(events, 902)
        client.disconnect.assert_awaited_once()
        assert worker.cancelled() and current.queue.empty()
        await assert_absent(events)


@pytest.mark.parametrize("action", ["manual", "idle", "alone"])
async def test_same_client_reconnected_while_waiting(action):
    events = await connected()
    client = events.guild.voice_client
    clear = events.cog._clear_queue_only

    async def switch(*args, **kwargs):
        result = await clear(*args, **kwargs) if action == "manual" else True
        client.session_id = "new"
        events.me.voice = state(client.channel, "new")
        return result

    if action == "manual":
        with patch.object(events.cog, "_clear_queue_only", switch):
            await leave(events, 1001)
    else:
        client.channel.members.clear()
        events.cog._get_guild_toggle_value = switch
        if action == "idle":
            await events.cog._disconnect_idle(events.guild)
        else:
            with patch.object(voice, "atualizar_ocupacao_ou_agendar_idle", AsyncMock(return_value=False)), \
                    patch.object(voice.asyncio, "sleep", AsyncMock()):
                await events.cog._disconnect_if_alone_or_only_bots(events.guild)
    assert client.session_id == "new"
    client.disconnect.assert_not_awaited()
    events.guild.change_voice_state.assert_not_awaited()
    client.channel.members.append(SimpleNamespace(bot=False))
    await events.cog.on_voice_state_update(events.me, state(None, "new"), events.me.voice)
    if action == "manual":
        await replay_then_leave(events, 1001, 1002)
    else:
        release_on_disconnect(events)
        await leave(events, 1002)
        client.disconnect.assert_awaited_once()
        await assert_absent(events)
