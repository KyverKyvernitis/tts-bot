"""Rodada 5. Reentrega da mesma mensagem ao despachante com duas instâncias."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from test_rust_tts_guild_writes import Collection, GUILD, OTHER, open_bot, publish, seven
from test_rust_tts_voice_session_events import Events, X, Y
from cogs.tts.prefix import dispatch_prefix_control_command, match_prefix_control_command


pytestmark = pytest.mark.asyncio
CHANNEL = "tts_voice_channel_id"
TOKEN = "tts_voice_session_id"
IDENTITY = {"type": "guild", "guild_id": GUILD}


def pair(doc):
    return doc.get(CHANNEL, 0), doc.get(TOKEN)


def targets_original(query, original):
    return all(query.get(k) == v for k, v in IDENTITY.items()) and pair(query) == original


async def start_queue(cog):
    cog._ensure_worker(GUILD)
    task = cog.guild_states[GUILD].worker_task
    await asyncio.sleep(0)
    assert not task.done() and cog.guild_states[GUILD].queue.empty()
    return task


def release_on_disconnect(events):
    vc = events.guild.voice_client

    async def disconnect(*, force):
        events.guild.voice_client = events.me.voice = None

    vc.disconnect.side_effect = disconnect
    return vc


async def enter_route(events, route, original):
    """Uma conexão real recebe UUID novo, mesmo ao voltar ao mesmo canal."""
    tokens = {original[1]}
    for index, channel in enumerate(route):
        await events.enter(channel, f"new-{index}")
        actual, token = events.db.get_tts_voice_session(GUILD)
        assert actual == channel and token not in tokens and UUID(token).int
        tokens.add(token)


def check_reader(db, actual):
    assert db.get_tts_voice_session(GUILD) == (actual if actual[0] else None)
    assert db.iter_tts_voice_channel_ids() == ({GUILD: actual[0]} if actual[0] else {})
    assert db.guild_cache[OTHER] == seven(OTHER)


@pytest.mark.parametrize("worker, refresh", [
    pytest.param(True, True, id="worker-refresh"),
    pytest.param(False, True, id="without-worker"),
    pytest.param(True, False, id="without-refresh"),
])
@pytest.mark.parametrize("route", [(X,), (Y,), (Y, X)], ids=["x", "y", "y-x"])
async def test_dispatch_same_leave_after_losing_the_first_reply(worker, refresh, route):
    coll = Collection()
    publish(coll, 10)
    coll.guild["music_volume"] = 0.4
    initial = deepcopy(coll.docs)
    first = Events(await open_bot(coll))
    await first.enter(X, "old")
    original = first.db.get_tts_voice_session(GUILD)
    assert original[0] == X and UUID(original[1]).int

    msg = SimpleNamespace(
        id=1, guild=first.guild, content="_leave", channel=SimpleNamespace(send=AsyncMock()),
    )
    command = match_prefix_control_command(msg.content, coll.guild["bot_prefix"])
    assert command.kind == "leave"
    task = await start_queue(first.cog) if worker else None
    vc = release_on_disconnect(first)
    coll.timeout = "after"
    start = len(coll.writes)
    assert await dispatch_prefix_control_command(first.cog, msg, command)
    vc.disconnect.assert_awaited_once()
    assert first.guild.voice_client is None
    assert task is None or task.cancelled()
    assert coll.timeout is None and coll.guild[CHANNEL] == 0 and TOKEN not in coll.guild
    (query, _, upsert), = coll.writes[start:]
    assert targets_original(query, original) and not upsert

    second = Events(await open_bot(coll, restart=True))
    await enter_route(second, route, original)
    winner = second.db.get_tts_voice_session(GUILD)
    if refresh:
        await first.db.reload_guild_cache(GUILD)
        assert first.db.get_tts_voice_session(GUILD) == winner

    # A repetição pode ser ignorada ou consultar a sessão antiga. Nunca usar
    # o UUID da segunda instância, mesmo se o canal coincidir.
    start = len(coll.writes)
    assert await dispatch_prefix_control_command(first.cog, msg, command)
    wrong = [q for q, _, upsert in coll.writes[start:] if upsert or not targets_original(q, original)]
    vc.disconnect.assert_awaited_once()
    second.guild.voice_client.disconnect.assert_not_awaited()
    fresh = await open_bot(coll, restart=True)
    loaded = pair(fresh.guild_cache[GUILD])
    check_reader(fresh, loaded)
    await fresh.reload_guild_cache(GUILD)
    reloaded = pair(fresh.guild_cache[GUILD])
    check_reader(fresh, reloaded)
    assert (loaded, reloaded, wrong) == (winner, winner, [])
    initial[0].update({CHANNEL: winner[0], TOKEN: winner[1]})
    assert fresh.guild_cache[GUILD] == coll.guild == initial[0]
    assert coll.docs == initial
