"""Rodada 7. Regressão mínima de test_tardio.py de Órion na #32."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from test_rust_tts_voice_leave_boot import restore_after_restart, startup
from test_rust_tts_voice_leave_confirmation import reply
from test_rust_tts_voice_leave_dispatch import check_reader
from test_rust_tts_voice_leave_lifecycle import leave, release_on_disconnect
from test_rust_tts_voice_session_events import GUILD, open_bot, state, voice


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["boot", "runtime"])
@pytest.mark.parametrize("registered", [False, True], ids=["absent", "registered"])
@pytest.mark.parametrize("fault", [False, True], ids=["exited", "still-present"])
async def test_leave_before_handshake(mode, registered, fault):
    events, channel, _ = await startup()
    if mode == "runtime":
        await events.enter(channel.id, "original")
        events.cog._runtime_should_restore_voice = AsyncMock(return_value=True)
    client = SimpleNamespace(
        guild=events.guild, channel=channel, connected=False, session_id=None, disconnect=AsyncMock(),
    )
    replies = []

    async def connect(**kwargs):
        if registered:
            events.guild.voice_client = client
        replies.append(reply((await leave(events, 102)).channel.send))
        check_reader(events.db, (0, None))
        events.guild.voice_client = client
        client.session_id = "late"
        client.connected = True
        events.me.voice = state(channel, "late")
        await events.cog.on_voice_state_update(events.me, state(None, "late"), events.me.voice)
        release_on_disconnect(events)
        if fault:
            client.disconnect.side_effect = TimeoutError("faltou confirmação")
        return client

    channel.connect = AsyncMock(side_effect=connect)
    with patch.object(voice.asyncio, "sleep", new=AsyncMock()):
        if mode == "boot":
            await events.cog._restore_voice_sessions_after_ready()
        else:
            await events.deliver_exit(events.me.voice)
            await asyncio.wait_for(events.cog._runtime_voice_restore_tasks[GUILD], timeout=3)
    channel.connect.assert_awaited_once()
    client.disconnect.assert_awaited_once()
    assert client.connected == fault and (events.me.voice is not None) == fault
    fresh = await open_bot(events.db.coll, restart=True)
    check_reader(fresh, (0, None))
    assert await restore_after_restart(fresh) == 0
    (answer,) = replies
    # Manter o comparativo mínimo de Órion. A prova com MongoDB também
    # rejeita respostas prematuras quando o cliente acaba desconectando.
    assert "Saí da call" in answer or "confirmar" in answer
    if fault or not registered:
        assert "Saí da call" not in answer and "confirmar" in answer
