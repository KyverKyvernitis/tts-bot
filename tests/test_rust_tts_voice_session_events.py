"""Eventos reais do TTS com Discord simulado e SettingsDB em memória."""
import asyncio
from copy import deepcopy
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from test_rust_tts_guild_writes import Collection, GUILD, open_bot


# O módulo de áudio cria suas pastas no import. Não carregar a configuração do bot.
with TemporaryDirectory() as tmp, patch.dict(sys.modules, {
    "config": SimpleNamespace(TTS_TEMP_DIR=tmp, TTS_PIPER_MODEL_NAME="fake"),
}):
    from cogs.tts import cog as voice


pytestmark = pytest.mark.asyncio
X, Y = 411, 422


def state(channel, session_id):
    return SimpleNamespace(channel=channel, session_id=session_id, self_deaf=True)


class Events:
    def __init__(self, db):
        self.db = db
        self.guild = SimpleNamespace(id=GUILD, voice_client=None, get_channel=lambda _: None,
                                     change_voice_state=AsyncMock())
        self.me = self.guild.me = SimpleNamespace(id=99, guild=self.guild, voice=None, bot=True)
        bot = SimpleNamespace(settings_db=db, voice_clients=[], get_guild=lambda _: self.guild,
                              get_channel=lambda _: None, get_cog=lambda _: None,
                              is_closed=lambda: False, wait_until_ready=AsyncMock())
        with patch.object(voice, "get_gtts_languages", return_value={"pt": "Português"}):
            self.cog = voice.TTSVoice(bot)
        self.cog._schedule_voice_incident_recovery = Mock()
        self.cog._schedule_worker_voice_agent_clear_session = Mock()
        self.cog._voice_auto_restore_enabled = False

    async def enter(self, channel_id, session_id):
        channel = SimpleNamespace(id=channel_id, members=[SimpleNamespace(bot=False)])
        self.guild.voice_client = SimpleNamespace(
            channel=channel, guild=self.guild, session_id=session_id, connected=True,
            disconnect=AsyncMock(),
        )
        self.me.voice = state(channel, session_id)
        await self.cog.on_voice_state_update(self.me, state(None, session_id), self.me.voice)
        assert self.db.get_tts_voice_channel_id(GUILD) == channel_id
        return self.me.voice

    async def deliver_exit(self, before):
        # Uma reentrega antiga não muda o cliente atual do gateway.
        if self.me.voice is before:
            self.me.voice = self.guild.voice_client = None
        await self.cog.on_voice_state_update(self.me, before, state(None, before.session_id))

    async def assert_current(self, channel_id, expected):
        assert self.db.coll.guild == expected
        assert self.db.get_tts_voice_channel_id(GUILD) == channel_id
        restart = await open_bot(self.db.coll, restart=True)
        assert restart.get_tts_voice_channel_id(GUILD) == channel_id
        assert restart.iter_tts_voice_channel_ids() == {GUILD: channel_id}
        assert self.db.guild_cache[GUILD].get("tts_voice_session_id") == expected.get("tts_voice_session_id")
        assert restart.guild_cache[GUILD].get("tts_voice_session_id") == expected.get("tts_voice_session_id")


async def connected():
    events = Events(await open_bot(Collection()))
    await events.enter(X, "first")
    return events


async def test_duplicate_confirmation_and_new_connection_to_same_channel():
    events = await connected()
    assert events.db.coll.guild.get("tts_voice_session_id"), "falta a identidade da conexão"
    first = events.db.get_tts_voice_session(GUILD)
    assert first and first[0] == X and first[1] and first[1] != "first"
    await events.cog.on_voice_state_update(events.me, state(None, "first"), events.me.voice)
    assert events.db.get_tts_voice_session(GUILD) == first
    await events.enter(X, "second")
    second = events.db.get_tts_voice_session(GUILD)
    assert second[0] == X and second[1] and second[1] not in (first[1], "second")
    assert events.db.coll.guild["tts_voice_session_id"] == second[1]


@pytest.mark.parametrize("action", ["event", "manual", "idle"])
async def test_exit_without_reconnection_clears_remembered_channel(action):
    events = await connected()
    if action == "event":
        await events.deliver_exit(events.me.voice)
    else:
        vc = events.guild.voice_client
        vc.channel.members.clear()
        if action == "manual":
            await events.cog._disconnect_and_clear(events.guild)
        else:
            await events.cog._disconnect_idle(events.guild)
        vc.disconnect.assert_awaited_once()
    assert not events.db.coll.guild.get("tts_voice_channel_id")
    assert "tts_voice_session_id" not in events.db.coll.guild
    assert events.db.iter_tts_voice_channel_ids() == {}
    restart = await open_bot(events.db.coll, restart=True)
    assert restart.iter_tts_voice_channel_ids() == {}


@pytest.mark.parametrize("target", [X, Y])
@pytest.mark.parametrize("restore", [False, True])
async def test_delayed_exit_does_not_forget_or_restore_over_new_connection(target, restore):
    events = await connected()
    events.cog._voice_auto_restore_enabled = restore
    original = events.me.voice
    await events.enter(target, "second")
    expected = deepcopy(events.db.coll.guild)
    await events.deliver_exit(original)
    await events.assert_current(target, expected)
    assert events.cog._expected_voice_channel_ids[GUILD] == target


@pytest.mark.parametrize("target", [X, Y])
async def test_exit_redelivered_after_lost_reply_and_reconnection(target):
    events = await connected()
    original = events.me.voice
    events.db.coll.timeout = "after"
    await events.deliver_exit(original)
    assert events.db.coll.timeout is None
    assert not events.db.coll.guild.get("tts_voice_channel_id")
    assert "tts_voice_session_id" not in events.db.coll.guild
    await events.enter(target, "second")
    expected = deepcopy(events.db.coll.guild)
    await events.deliver_exit(original)
    await events.assert_current(target, expected)


@pytest.mark.parametrize("target", [X, Y])
@pytest.mark.parametrize("action", ["manual", "idle"])
async def test_reconnect_while_disconnecting(action, target):
    events = await connected()
    old = events.guild.voice_client
    old.channel.members.clear()
    expected = {}

    async def reconnect(*, force):
        await events.enter(target, "second")
        expected.update(deepcopy(events.db.coll.guild))

    old.disconnect.side_effect = reconnect
    if action == "manual":
        await events.cog._disconnect_and_clear(events.guild)
    else:
        await events.cog._disconnect_idle(events.guild)
    old.disconnect.assert_awaited_once()
    events.guild.voice_client.disconnect.assert_not_awaited()
    await events.assert_current(target, expected)


async def test_reconnect_while_waiting_for_worker_cancellation():
    events = await connected()
    expected = {}

    async def worker():
        try:
            await asyncio.Future()
        finally:
            await events.enter(X, "second")
            expected.update(deepcopy(events.db.coll.guild))

    task = asyncio.create_task(worker())
    events.cog._get_state(GUILD).worker_task = task
    await asyncio.sleep(0)
    await events.cog._disconnect_and_clear(events.guild)
    assert task.cancelled()
    events.guild.voice_client.disconnect.assert_not_awaited()
    await events.assert_current(X, expected)


@pytest.mark.parametrize("target", [None, X, Y])
async def test_missing_channel_at_boot_only_clears_original_session(target):
    events = await connected()
    boot = Events(await open_bot(events.db.coll, restart=True))
    boot.cog._voice_auto_restore_enabled = True
    if target:
        await events.enter(target, "second")
    expected = deepcopy(events.db.coll.guild)
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        await boot.cog._restore_voice_sessions_after_ready()
    if target:
        await boot.assert_current(target, expected)
    else:
        assert not events.db.coll.guild.get("tts_voice_channel_id")
        assert "tts_voice_session_id" not in events.db.coll.guild
        assert boot.db.iter_tts_voice_channel_ids() == {}


async def test_chatbot_temporary_connection_preserves_remembered_session():
    events = await connected()
    expected = deepcopy(events.db.coll.guild)
    written = len(events.db.coll.writes)
    events.cog._chatbot_temporary_voice_channels[GUILD] = Y
    temporary = SimpleNamespace(id=Y, members=[SimpleNamespace(bot=False)])
    events.guild.voice_client.channel = temporary
    original, events.me.voice = events.me.voice, state(temporary, "temporary")
    await events.cog.on_voice_state_update(events.me, original, events.me.voice)
    await events.deliver_exit(events.me.voice)
    assert len(events.db.coll.writes) == written
    await events.assert_current(X, expected)


@pytest.mark.parametrize("temporary, reconnect", [
    pytest.param(False, None, id="persistent"),
    pytest.param(False, X, id="persistent-new-x"),
    pytest.param(False, Y, id="persistent-new-y"),
    pytest.param(True, None, id="temporary"),
    pytest.param(True, X, id="temporary-new-x"),
])
async def test_chatbot_leave_only_forgets_its_own_persistent_session(temporary, reconnect):
    events = await connected()
    vc = events.guild.voice_client
    channel_id = Y if temporary else X
    channel = Mock(spec=voice.discord.VoiceChannel, id=channel_id, members=[SimpleNamespace(bot=False)])
    before = events.me.voice
    vc.channel = channel
    events.me.voice = state(channel, vc.session_id)
    if temporary:
        events.cog._chatbot_temporary_voice_channels[GUILD] = Y
    await events.cog.on_voice_state_update(events.me, before, events.me.voice)
    ref = events.cog.chatbot_voice_session_ref(GUILD)
    assert ref
    expected = deepcopy(events.db.coll.guild)

    async def disconnect(*, force):
        nonlocal expected
        vc.connected = False
        if reconnect:
            await events.enter(reconnect, "second")
            expected = deepcopy(events.db.coll.guild)

    vc.disconnect.side_effect = disconnect
    result = await events.cog.chatbot_leave_voice(
        guild_id=GUILD, user_id=41, channel_id=channel_id, request_id="leave", session_ref=ref,
    )
    assert result["status"] == "executed"
    vc.disconnect.assert_awaited_once()
    if reconnect or temporary:
        await events.assert_current(reconnect or X, expected)
    else:
        assert not events.db.coll.guild.get("tts_voice_channel_id")
        assert "tts_voice_session_id" not in events.db.coll.guild
        assert not events.db.iter_tts_voice_channel_ids()


async def test_chatbot_move_gateway_confirmation_precedes_move_to_return():
    events = await connected()
    vc = events.guild.voice_client
    member = SimpleNamespace(id=41, bot=False)
    source = Mock(spec=voice.discord.VoiceChannel, id=X, members=[member])
    destination = Mock(spec=voice.discord.VoiceChannel, id=Y, members=[member])
    destination.permissions_for.return_value = SimpleNamespace(view_channel=True, connect=True, speak=True)
    member.voice = state(destination, "member")
    events.guild.get_member = lambda _: member
    events.guild.get_channel = lambda cid: destination if cid == Y else source
    vc.channel = source
    events.me.voice = state(source, vc.session_id)
    ref = events.cog.chatbot_voice_session_ref(GUILD)
    assert ref
    expected = deepcopy(events.db.coll.guild)
    written = len(events.db.coll.writes)

    async def move_to(channel):
        before = events.me.voice
        vc.channel = channel
        events.me.voice = state(channel, vc.session_id)
        await events.cog.on_voice_state_update(events.me, before, events.me.voice)

    vc.move_to = AsyncMock(side_effect=move_to)
    result = await events.cog.chatbot_move_voice(
        guild_id=GUILD, user_id=member.id, channel_id=Y, request_id="move", session_ref=ref,
    )
    assert result["status"] == "executed"
    vc.move_to.assert_awaited_once_with(destination)
    assert events.cog._chatbot_temporary_voice_channels[GUILD] == Y
    await events.assert_current(X, expected)
    assert len(events.db.coll.writes) == written
