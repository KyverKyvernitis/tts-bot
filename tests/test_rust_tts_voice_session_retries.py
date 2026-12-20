"""Reentregas do gateway após falha, reinício ou espera durante o evento."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from test_rust_tts_voice_session_events import (
    Collection, Events, GUILD, X, Y, connected, open_bot, state, voice,
)


pytestmark = pytest.mark.asyncio
CHANNEL = "tts_voice_channel_id"
TOKEN = "tts_voice_session_id"


@pytest.mark.parametrize("with_previous", [False, True], ids=["empty", "return-to-x"])
@pytest.mark.parametrize("fault", ["before", "after"])
@pytest.mark.parametrize("target, refresh", [
    pytest.param(None, False, id="duplicate"),
    pytest.param(X, False, id="new-x"),
    pytest.param(Y, False, id="new-y"),
    pytest.param(X, True, id="new-x-after-reload"),
    pytest.param(Y, True, id="new-y-after-reload"),
])
async def test_entry_replay_only_reconciles_the_original_attempt(with_previous, fault, target, refresh):
    coll = Collection()
    session = Events(await open_bot(coll))
    if with_previous:
        await session.enter(X, "previous")
    previous = deepcopy(coll.guild)
    channel = SimpleNamespace(id=X, members=[SimpleNamespace(bot=False)])
    before, current = state(None, "attempt"), state(channel, "attempt")
    session.me.voice = current
    session.guild.voice_client = SimpleNamespace(
        guild=session.guild, channel=channel, session_id="attempt", connected=True,
        disconnect=AsyncMock(),
    )
    coll.timeout = fault
    await session.cog.on_voice_state_update(session.me, before, current)
    assert coll.timeout is None
    token = coll.writes[-1][1]["$set"].get(TOKEN)
    if fault == "before":
        assert coll.guild == previous
    else:
        assert coll.guild.get(CHANNEL) == X
        assert coll.guild.get(TOKEN) == token

    if target:
        owner = Events(await open_bot(coll, restart=True))
        await owner.enter(target, "newer")
        expected = deepcopy(coll.guild)
        if refresh:
            await session.db.reload_guild_cache(GUILD)

    await session.cog.on_voice_state_update(session.me, before, current)
    if target:
        assert coll.guild == expected, "a confirmação antiga substituiu outra sessão"
    else:
        assert coll.guild.get(CHANNEL) == X
        assert coll.guild.get(TOKEN) == token, "a tentativa foi repetida com outra identidade"
    assert session.db.get_tts_voice_channel_id(GUILD) == (target or X)
    assert session.db.guild_cache[GUILD] == coll.guild
    if hasattr(session.db, "get_tts_voice_session"):
        assert token and token != previous.get(TOKEN)
    restart = await open_bot(coll, restart=True)
    assert restart.guild_cache[GUILD] == coll.guild


@pytest.mark.parametrize("target", [X, Y])
async def test_orphan_exit_after_restart_must_not_adopt_the_cached_identity(target):
    events = await connected()
    before = events.me.voice
    await events.enter(target, "new")
    expected = deepcopy(events.db.coll.guild)

    # O primeiro aviso do novo cog não pertence à sessão lida do banco.
    reboot = Events(await open_bot(events.db.coll, restart=True))
    await reboot.deliver_exit(before)
    await reboot.assert_current(target, expected)


@pytest.mark.parametrize("target", [X, Y])
async def test_old_entry_cannot_move_the_new_client_while_correcting_self_deaf(target):
    events = await connected()
    earlier = events.me.voice
    earlier.self_deaf = False

    async def interrupt(_):
        events.cog._voice_should_self_deaf = AsyncMock(return_value=True)
        await events.enter(target, "new")
        return True

    events.cog._voice_should_self_deaf = interrupt
    await events.cog.on_voice_state_update(events.me, state(None, "first"), earlier)
    events.guild.change_voice_state.assert_not_awaited()
    assert events.db.get_tts_voice_channel_id(GUILD) == target


@pytest.mark.parametrize("target", [X, Y])
async def test_failed_temporary_move_does_not_mark_the_original_connection(target):
    events = await connected()
    vc = events.guild.voice_client
    expected = deepcopy(events.db.coll.guild)
    source = Mock(spec=voice.discord.VoiceChannel, id=X, members=[])
    destination = Mock(spec=voice.discord.VoiceChannel, id=target, members=[])
    destination.permissions_for.return_value = SimpleNamespace(view_channel=True, connect=True, speak=True)
    events.guild.get_channel = lambda _: destination
    events.guild.get_member = lambda uid: SimpleNamespace(id=uid, voice=state(destination, "member"))
    vc.channel = source
    events.me.voice = state(source, vc.session_id)
    vc.move_to = AsyncMock(side_effect=TimeoutError("resposta perdida"))
    result = await events.cog.chatbot_move_voice(
        guild_id=GUILD, user_id=41, channel_id=target, request_id="temp",
    )
    assert result["status"] == "uncertain"
    assert not events.cog._chatbot_temporary_voice_channels
    await events.assert_current(X, expected)
