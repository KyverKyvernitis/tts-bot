"""Rodada 7. Provas handshake.py e gateway.py de Órion na #32.

    python3 -B tests/verify_rust_tts_voice_connect_mongo.py /caminho/do/mongod

Usa o registro e a desconexão do discord.py 2.7.1 sem abrir voz ou gateway.
Os dois últimos cenários repetem casos da segunda matriz com relógio real.
"""
import asyncio
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
from discord.voice_state import ConnectionFlowState, VoiceConnectionState

from verify_rust_tts_guild_mongo import GUILD, SettingsDB, disposable_server
from verify_rust_tts_voice_leave_mongo import check_index, model
from test_rust_tts_voice_leave_boot import boot_channel, restore_after_restart, visible_client
from test_rust_tts_voice_leave_confirmation import reply
from test_rust_tts_voice_leave_dispatch import CHANNEL, IDENTITY, TOKEN, check_reader, pair, targets_original
from test_rust_tts_voice_leave_lifecycle import leave
from test_rust_tts_voice_session_events import Events, X, state, voice


# Falha física, momento do evento de voz, ID do último comando.
HANDSHAKE = (
    ("ok", "during", 102), ("after", "during", 102), ("before", "during", 102),
    ("before", "after", 102), ("before", "update", 102), ("before", "update", 103),
)
CASES = {
    "handshake": HANDSHAKE,
    "gateway": (*HANDSHAKE, ("silent", "update", 102)),
    "real": (("before", "after", 102),),
}


@dataclass
class Observation:
    reply: str
    active: bool
    after_event: tuple
    document: dict


def install_channel(events, channel):
    """Expor o cliente antes da conclusão de VoiceChannel.connect."""
    bot, guild = events.cog.bot, events.guild
    clients = []

    def install(gid, client):
        assert gid == GUILD and guild.voice_client is None
        assert type(client) is discord.VoiceClient
        clients.append(client)
        bot.voice_clients.append(client)
        guild.voice_client = client

    def remove(gid):
        assert gid == GUILD
        # O transporte e o cliente podem remover o mesmo registro.
        if guild.voice_client is not None:
            bot.voice_clients.remove(guild.voice_client)
            guild.voice_client = None

    bot._connection = channel._state = SimpleNamespace(
        loop=asyncio.get_running_loop(), _get_client=lambda: bot, _add_voice_client=install,
        _remove_voice_client=remove, _get_voice_client=lambda gid: guild.voice_client,
    )
    channel.guild = guild
    channel._get_voice_client_key = MethodType(discord.VoiceChannel._get_voice_client_key, channel)
    channel.connect = MethodType(discord.VoiceChannel.connect, channel)
    return clients


async def race(events, channel, group, mode, fault, event):
    gateway = group != "handshake"
    original = events.db.get_tts_voice_session(GUILD)
    assert original[0] == X and original[1]
    clients = install_channel(events, channel)
    present, release = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    transport = SimpleNamespace(session_id=None, connected=False)
    transport.is_connected = lambda: transport.connected

    async def connect(connection, **kwargs):
        connection.timeout = 0.08
        present.set()
        await release.wait()
        connection.session_id = "late"
        if gateway:
            connection.state = ConnectionFlowState.connected
        else:
            connection.connected = True
        events.me.voice = state(channel, "late")
        if event != "after":
            await events.cog.on_voice_state_update(events.me, state(None, "late"), events.me.voice)

    async def disconnect(**kwargs):
        if gateway:
            assert kwargs == {"channel": None}
        first = disconnect_request.await_count == 1
        if first and fault == "before":
            raise TimeoutError("saída não recebida")
        if first and fault == "silent":
            return
        transport.connected = False
        events.me.voice = None
        if first and fault == "after":
            raise TimeoutError("saída aplicada sem resposta")
        if first and gateway:
            loop.call_soon(clients[0]._connection._disconnected.set)

    sleep = asyncio.sleep

    async def fast(seconds, *args, **kwargs):
        return await sleep(0 if seconds in (4, 6) else seconds, *args, **kwargs)

    with ExitStack() as stack:
        if gateway:
            # A rotina de desconexão é a da biblioteca, inclusive a limpeza
            # local em caso de timeout ou silêncio do gateway.
            disconnect_request = events.guild.change_voice_state
            disconnect_request.side_effect = disconnect
            stack.enter_context(patch("discord.voice_state.SocketReader"))
            stack.enter_context(patch.object(VoiceConnectionState, "connect", connect))
        else:
            transport.connect = AsyncMock(side_effect=partial(connect, transport))
            transport.disconnect = disconnect_request = AsyncMock(side_effect=disconnect)
            stack.enter_context(patch.object(discord.VoiceClient, "create_connection_state", return_value=transport))
        if group != "real":
            stack.enter_context(patch.object(voice.asyncio, "sleep", fast))
        start = loop.time()
        if mode == "boot":
            task = asyncio.create_task(events.cog._restore_voice_sessions_after_ready())
        else:
            await events.deliver_exit(events.me.voice)
            task = events.cog._runtime_voice_restore_tasks[GUILD]
        try:
            await asyncio.wait_for(present.wait(), timeout=15)
            if group == "real":
                elapsed = loop.time() - start
                print(mode, f"espera real {elapsed:.3f}s")
                assert elapsed >= (6 if mode == "boot" else 4) - 0.01
            client = events.guild.voice_client
            assert client is clients[0] and client.channel is channel
            assert client.session_id is events.me.voice is None and not client.is_connected()
            assert GUILD in events.cog._voice_restore_targets
            with patch.object(events.db.coll, "update_one", wraps=events.db.coll.update_one) as write:
                message = await asyncio.wait_for(leave(events, 102), timeout=5)
            write.assert_called_once()
            assert targets_original(write.call_args.args[0], original)
            assert not write.call_args.kwargs.get("upsert")
            answer = reply(message.channel.send)
            assert not task.done() and not release.is_set()
            assert pair(await events.db.coll.find_one(IDENTITY)) == (0, None)
            check_reader(events.db, (0, None))
        finally:
            release.set()
            await asyncio.wait_for(task, timeout=10)

    assert len(clients) == 1
    active = events.me.voice is not None
    assert active == (fault in ("before", "silent"))
    if active:
        assert events.me.voice.channel is channel and events.me.voice.session_id == "late"
    if gateway:
        disconnect_request.assert_awaited_once_with(channel=None)
        assert not events.guild.voice_client and not events.cog.bot.voice_clients and not client.is_connected()
    else:
        transport.connect.assert_awaited_once()
        disconnect_request.assert_awaited_once()
        assert client.is_connected() == active
    return answer, active, client, disconnect_request


async def prepare(uri, name, group, mode, fault, event, last_id):
    db = SettingsDB(uri, "voice_connect", name)
    try:
        await db._ensure_indexes()
        await check_index(db.coll)
        await db.coll.insert_many(model().docs)
        await db.load_cache()
        await Events(db).enter(X, "initial")
        events, channel = boot_channel(db)
        if mode == "runtime":
            await events.enter(X, "previous")
            events.cog._runtime_should_restore_voice = AsyncMock(return_value=True)
        answer, active, client, disconnect = await race(events, channel, group, mode, fault, event)
        assert pair(await db.coll.find_one(IDENTITY)) == (0, None)
        if active and event in ("after", "update"):
            before = state(channel if event == "update" else None, "late")
            await events.cog.on_voice_state_update(events.me, before, events.me.voice)
        after_event = pair(await db.coll.find_one(IDENTITY))
        check_reader(db, after_event)
        with patch.object(db.coll, "update_one", wraps=db.coll.update_one) as repeated_write:
            (await leave(events, 102)).channel.send.assert_not_awaited()
        repeated_write.assert_not_called()
        assert pair(await db.coll.find_one(IDENTITY)) == after_event
        disconnect.assert_awaited_once()
        if last_id == 103:
            assert "Saí da call" in reply((await leave(events, 103)).channel.send)
            assert not client.is_connected() and not events.me.voice and not events.guild.voice_client
            assert disconnect.await_count == 2
        final = await db.coll.find_one(IDENTITY, {"_id": 0})
        assert {k: v for k, v in final.items() if k not in (CHANNEL, TOKEN)} == model().guild
        assert db.guild_cache[GUILD] == final
        check_reader(db, pair(final))
        return Observation(answer, active, after_event, final)
    finally:
        db.client.close()


async def restart(uri, name, observed, real):
    db = SettingsDB(uri, "voice_connect", name)
    try:
        await check_index(db.coll)
        await db.load_cache()
        assert db.guild_cache[GUILD] == observed.document
        records = [doc async for doc in db.coll.find({}, {"_id": 0})]
        expected = [observed.document, *model().docs[1:]]
        assert len(records) == len(expected) and all(doc in records for doc in expected)
        check_reader(db, pair(observed.document))
        assert await db.reload_guild_cache(GUILD) == observed.document
        check_reader(db, pair(observed.document))
        if not real:
            return await restore_after_restart(db)
        events, channel = boot_channel(db)
        channel.connect = AsyncMock(side_effect=lambda **kw: visible_client(events, channel))
        await events.cog._restore_voice_sessions_after_ready()
        return channel.connect.await_count
    finally:
        db.client.close()


async def run(binary, folder):
    saved = {}
    with disposable_server(binary, folder) as uri:
        for group, cases in CASES.items():
            for mode in ("boot", "runtime"):
                for fault, event, last_id in cases:
                    name = f"{group}_{mode}_{fault}_{event}_{last_id}"
                    saved[name] = await prepare(uri, name, group, mode, fault, event, last_id)

    totals = {group: Counter() for group in CASES}
    failures = []
    with disposable_server(binary, folder) as uri:
        for name, row in saved.items():
            group = name.split("_", 1)[0]
            joins = await restart(uri, name, row, group == "real")
            assert joins == int(bool(row.document[CHANNEL]))
            early = "Saí da call" in row.reply
            wrong = early and (row.active or joins > 0)
            returned = row.after_event != (0, None) or row.document[CHANNEL] != 0 or TOKEN in row.document
            # O placar de Órion separa os controles que acabaram desconectando.
            # O teste também rejeita confirmação antecipada nesses controles.
            totals[group].update(total=1, ok=int(not wrong and not returned and not joins),
                                 falsos=int(wrong), antecipados=int(early), retornos=joins)
            print(name, repr(row.reply), "ativo", row.active, "após evento", row.after_event[0], "retornos", joins)
            if early or "confirmar" not in row.reply or returned or joins:
                failures.append(name)
    print("discord.py", discord.__version__)
    for group, counts in totals.items():
        print(group, "critério de Órion", f"{counts['ok']}/{counts['total']}", "falsos sucessos", counts["falsos"],
              "retornos", counts["retornos"], "respostas antecipadas", counts["antecipados"])
    assert not failures, failures


if __name__ == "__main__":
    if not __debug__ or len(sys.argv) != 2 or not Path(sys.argv[1]).is_file():
        raise SystemExit("Use Python sem -O e informe apenas o caminho do executável mongod local")
    with TemporaryDirectory(prefix="tts-voice-connect-") as temp:
        asyncio.run(run(str(Path(sys.argv[1]).resolve()), Path(temp)))
