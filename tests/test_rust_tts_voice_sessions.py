"""03D. A saída identifica a conexão que a motivou, mesmo após reentrega."""
from copy import deepcopy

import pytest

from test_rust_tts_guild_writes import Collection, GUILD, OTHER, VOICE, open_bot, publish

pytestmark = pytest.mark.asyncio

X = 234567890123456789
Y = X + 1
Z = X + 2
CHANNEL = "tts_voice_channel_id"
SESSION = "tts_voice_session_id"


class VoiceCollection(Collection):
    """Ceder ao segundo cliente uma vez, antes de aplicar o filtro do primeiro."""

    interleave = None

    async def update_one(self, *args, **kwargs):
        hook, self.interleave = self.interleave, None
        if hook:
            await hook()
        return await super().update_one(*args, **kwargs)


# A referência eca139fb só permite observar o canal. Exercitar nela a perda
# da sessão em vez de interromper a reprodução por falta dos argumentos novos.
def capture(db):
    if hasattr(db, "get_tts_voice_session"):
        return db.get_tts_voice_session(GUILD)
    channel = db.get_tts_voice_channel_id(GUILD)
    return (channel, None) if channel else None


async def enter(db, channel, token):
    kwargs = {"session_id": token} if hasattr(db, "get_tts_voice_session") else {}
    await db.set_tts_voice_channel_id(GUILD, channel, **kwargs)
    assert db.get_tts_voice_channel_id(GUILD) == channel
    if kwargs:
        assert capture(db) == (channel, token)


async def leave(db, original):
    kwargs = {"expected_session": original} if hasattr(db, "get_tts_voice_session") else {}
    return await db.set_tts_voice_channel_id(GUILD, None, **kwargs)


async def clients(*, revision=10, untagged=False):
    coll = VoiceCollection()
    publish(coll, revision)
    coll.guild.update(music_volume=0.4, bot_prefix="!", tts_access={"voice_required": False})
    coll.docs[2][CHANNEL] = Z
    if untagged:
        coll.guild[CHANNEL] = X
    first = await open_bot(coll)
    if not untagged:
        await enter(first, X, "initial")
    second = await open_bot(coll)
    assert capture(second) == capture(first)
    return coll, first, second


def siblings(coll):
    docs = deepcopy(coll.docs)
    docs[0].pop(CHANNEL, None)
    docs[0].pop(SESSION, None)
    return docs


async def check_restart(coll, expected, unrelated):
    # Apenas os registros persistidos passam para as duas instâncias sem cache.
    saved = Collection()
    saved.docs = deepcopy(coll.docs)
    saved.guild, saved.birthday = saved.docs[:2]
    loaded = await open_bot(saved, restart=True)
    reloaded = await open_bot(saved)
    await reloaded.reload_guild_cache(OTHER)
    active = {OTHER: Z}
    if expected:
        active[GUILD] = expected[0]
    for reader in (loaded, reloaded):
        assert reader.iter_tts_voice_channel_ids() == active
        assert capture(reader) == expected
        assert reader.guild_cache[GUILD] == coll.guild
        assert reader.guild_cache[OTHER] == unrelated[2]
    assert loaded.user_cache[GUILD, 41]["tts_enabled"] is False
    assert coll.guild.get(SESSION) == (expected[1] if expected else None)
    assert siblings(coll) == unrelated


@pytest.mark.parametrize("path, untagged", [
    pytest.param((Y,), False, id="x-y"),
    pytest.param((X,), False, id="x-x"),
    pytest.param((Y, X), False, id="x-y-x"),
    pytest.param((X,), True, id="untagged-x-x"),
])
async def test_old_leave_overlaps_a_new_connection(path, untagged):
    coll, first, second = await clients(untagged=untagged)
    original, unrelated = capture(first), siblings(coll)

    async def reconnect():
        for index, channel in enumerate(path):
            await enter(second, channel, f"connection-{index}")

    # Nenhuma mudança de revisão. O canal também pode voltar ao mesmo valor.
    coll.interleave = reconnect
    applied = await leave(first, original)
    assert coll.interleave is None
    current = capture(second)
    await check_restart(coll, current, unrelated)
    assert current != original
    assert capture(first) == current
    assert applied is False


@pytest.mark.parametrize("path, retry", [
    pytest.param((Y,), False, id="lost-without-retry"),
    pytest.param((Y,), True, id="retry-after-y"),
    pytest.param((X,), True, id="retry-after-x"),
    pytest.param((Y, X), True, id="retry-after-y-x"),
])
async def test_lost_leave_reply_preserves_the_original_decision(path, retry):
    coll, first, second = await clients(revision=7)
    original = capture(first)
    coll.timeout = "after"
    with pytest.raises(TimeoutError):
        await leave(first, original)
    assert not coll.guild.get(CHANNEL)
    assert SESSION not in coll.guild

    publish(coll, 10)
    await second.reload_guild_cache(GUILD)
    await second.set_guild_tts_defaults(GUILD, bot_prefix="?", voice=VOICE)
    await second.set_tts_voice_required(GUILD, True)
    draft = second._get_guild_doc(GUILD)
    draft["music_volume"] = 0.75
    await second._save_guild_doc(GUILD, draft)
    unrelated = siblings(coll)
    for index, channel in enumerate(path):
        await enter(second, channel, f"rejoined-{index}")

    current = capture(second)
    if retry:
        # Mesmo com a leitura nova no cache, reenviar a identidade capturada antes da saída.
        await first.reload_guild_cache(GUILD)
        assert capture(first) == current
        await leave(first, original)
    await check_restart(coll, current, unrelated)
    assert coll.guild["dashboard_section_revisions"] == {"tts": 9, "birthday": 10}
    assert coll.guild["tts_last_disabled_revision"] == 8
    assert coll.guild["music_volume"] == 0.75
    assert coll.guild["tts_access"]["voice_required"] is True
    assert coll.guild["bot_prefix"] == "?"


@pytest.mark.parametrize("duplicate", [False, True], ids=["stable", "same-connection"])
async def test_same_connection_can_leave_across_a_dashboard_change(duplicate):
    coll, first, second = await clients(revision=7)
    original = capture(first)
    if duplicate:
        await enter(second, X, "initial")
        assert capture(second) == original
    expected = deepcopy(coll)
    publish(expected, 10)
    coll.before_update = lambda: publish(coll, 10)
    applied = await leave(first, original)
    assert coll.before_update is None
    await check_restart(coll, None, siblings(expected))
    assert capture(first) is None
    if hasattr(first, "get_tts_voice_session"):
        assert applied is True


async def test_no_session_at_decision_cannot_clear_a_later_connection():
    coll = VoiceCollection()
    coll.docs[2][CHANNEL] = Z
    first = await open_bot(coll)
    original = capture(first)
    assert original is None
    second = await open_bot(coll)
    await enter(second, X, "later")
    unrelated = siblings(coll)
    await leave(first, original)
    await check_restart(coll, capture(second), unrelated)


async def test_cold_cache_cannot_adopt_an_unknown_versioned_connection_for_removal():
    coll, first, second = await clients()
    first.guild_cache.clear()
    await enter(second, Y, "unknown")
    unrelated = siblings(coll)
    await first.set_tts_voice_channel_id(GUILD, None)
    await check_restart(coll, capture(second), unrelated)
    assert capture(first) == capture(second)


async def test_compatibility_api_assigns_distinct_sessions_for_rejoins():
    coll, first, second = await clients()
    unrelated = siblings(coll)
    await first.set_tts_voice_channel_id(GUILD, X)
    previous = capture(first)
    await second.set_tts_voice_channel_id(GUILD, X)
    current = capture(second)
    await first.set_tts_voice_channel_id(GUILD, None)
    await check_restart(coll, current, unrelated)
    assert previous[1] and current[1] and previous != current
    await second.set_tts_voice_channel_id(GUILD, None)
    await check_restart(coll, None, unrelated)


@pytest.mark.parametrize("next_channel", [None, Y, X], ids=["stable", "new-y", "new-x"])
async def test_restore_cannot_overwrite_an_intervening_connection(next_channel):
    coll, first, second = await clients()
    original, unrelated = capture(first), siblings(coll)
    if next_channel:
        coll.interleave = lambda: enter(second, next_channel, "new")

    kwargs = {}
    if hasattr(first, "get_tts_voice_session"):
        kwargs = {"session_id": "restored", "expected_session": original}
    applied = await first.set_tts_voice_channel_id(GUILD, X, **kwargs)
    assert coll.interleave is None
    expected = capture(second) if next_channel else (X, kwargs.get("session_id"))
    await check_restart(coll, expected, unrelated)
    assert capture(first) == expected
    if next_channel:
        assert expected != original
    if kwargs:
        assert applied is (next_channel is None)
