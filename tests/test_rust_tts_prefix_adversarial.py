"""03D. Intercalações no último instante antes e depois de update_one.

Os casos de nulo, ausência e criação usam OSAKA_TEST_MONGOD (executável
local) para testar as condições com as regras de igualdade do próprio banco.
"""
import asyncio
from copy import deepcopy
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from test_rust_tts_guild_writes import (
    Collection, GUILD, OTHER, VOICE, assert_persisted, open_bot, publish, seven,
)
from test_rust_tts_prefixes import submit


pytestmark = pytest.mark.asyncio
RAW = ("bot_prefix", "atts_prefix", "teto_prefix", "edge_prefix", "gtts_prefix", "tts_prefix")
KEY = {"type": "guild", "guild_id": GUILD}


def active():
    coll = Collection()
    coll.guild.update(
        tts_voice_channel_id=100, tts_voice_session_id="A",
        tts_access={"voice_required": True, "ignored_ids": ["15"]},
        ignored_tts_role_id=16, ignored_tts_role_enabled=True,
    )
    return coll


@pytest.mark.parametrize("changed", RAW)
async def test_collision_without_revision_rejects_the_whole_edit(changed):
    coll = active()
    db = await open_bot(coll)
    requested = "atts_prefix" if changed == "bot_prefix" else "bot_prefix"
    external = dict(deepcopy(coll.guild), **{changed: "?"})
    coll.before_update = lambda: coll.guild.update(deepcopy(external))
    with pytest.raises(ValueError, match="não podem ser iguais"):
        await db.set_guild_tts_defaults(
            GUILD, **{requested: "?"}, enabled=False, voice=VOICE, ignored_tts_role_enabled=False,
        )
    assert len(coll.writes) == 1
    assert db.guild_cache[GUILD] == external
    await assert_persisted(coll, external)


async def test_independent_guild_and_compatible_edits_can_finish_during_retry():
    coll = active()
    db, peer = await open_bot(coll), await open_bot(coll)
    write = coll.update_one
    expected = dict(deepcopy(coll.guild), bot_prefix="?", edge_prefix="+",
                    tts_voice_channel_id=101, tts_voice_session_id="B")
    expected["tts_defaults"]["voice"] = VOICE
    expected["tts_access"]["voice_required"] = False

    async def competing_clients(*args, **kwargs):
        # A trava da primeira guilda está tomada neste instante.
        coll.update_one = write
        await asyncio.wait_for(db.set_guild_tts_defaults(OTHER, bot_prefix="?"), 2)
        await peer.set_guild_tts_defaults(GUILD, edge_prefix="+", voice=VOICE)
        await peer.set_tts_voice_channel_id(GUILD, 101, session_id="B")
        await peer.set_tts_voice_required(GUILD, False)
        return await write(*args, **kwargs)

    coll.update_one = competing_clients
    await db.set_guild_tts_defaults(GUILD, bot_prefix="?")
    fresh = await open_bot(coll, restart=True)
    assert fresh.guild_cache == db.guild_cache == {GUILD: expected, OTHER: dict(seven(OTHER), bot_prefix="?")}
    assert fresh.get_tts_voice_session(GUILD) == (101, "B")
    assert not fresh.get_guild_tts_defaults(GUILD)["voice_required"]


@pytest.mark.parametrize("modal", [False, True], ids=["direct", "modal"])
async def test_repeated_conflicts_stop_without_publishing(modal):
    coll = active()
    db = await open_bot(coll)
    original = deepcopy(coll.guild)

    def change():
        assert len(coll.writes) <= 5
        coll.guild["teto_prefix"] = str(len(coll.writes))
        coll.before_update = change

    coll.before_update = change
    if modal:
        ok, _, _ = await submit(db, GUILD, "bot")
        assert not ok
    else:
        with pytest.raises(RuntimeError, match="Conflito"):
            await db.set_guild_tts_defaults(GUILD, bot_prefix="?")
    assert len(coll.writes) == 5
    expected = dict(original, teto_prefix="5")
    assert db.guild_cache[GUILD] == expected
    await assert_persisted(coll, expected)


@pytest.mark.parametrize("fault", ["before", "after", "superseded", "unreadable", "unacknowledged"])
async def test_no_modal_success_or_second_write_when_unconfirmed(fault):
    coll = active()
    db = await open_bot(coll)
    before = deepcopy(coll.guild)
    expected = deepcopy(before)
    write, find = coll.update_one, coll.find

    def read(*args, **kwargs):
        if fault == "unreadable" and coll.writes:
            raise TimeoutError("releitura indisponível")
        return find(*args, **kwargs)

    async def uncertain(*args, **kwargs):
        if fault in ("before", "after"):
            coll.timeout = fault
        result = await write(*args, **kwargs)
        if fault == "superseded":
            # ACK recebido. Outro cliente publicou antes da confirmação.
            publish(coll, 9)
            coll.guild.update(bot_prefix="~", tts_voice_session_id="B")
        elif fault == "unacknowledged":
            result.acknowledged = False
        return result

    with patch.object(coll, "find", read), patch.object(coll, "update_one", uncertain):
        ok, _, reason = await submit(db, GUILD, "bot")
    assert not ok and len(coll.writes) == 1
    assert "confirmar" in reason
    if fault == "superseded":
        model = active()
        publish(model, 9)
        expected = dict(model.guild, bot_prefix="~", tts_voice_session_id="B")
    elif fault != "before":
        expected["bot_prefix"] = "?"
    assert db.guild_cache[GUILD] == (before if fault == "unreadable" else expected)
    await assert_persisted(coll, expected)


async def test_fresh_request_after_lost_reply_respects_intervening_edits():
    coll = active()
    db = await open_bot(coll)
    coll.timeout = "after"
    with pytest.raises(TimeoutError):
        await db.set_guild_tts_defaults(GUILD, bot_prefix="?")
    assert db.guild_cache[GUILD] == dict(active().guild, bot_prefix="?")
    publish(coll, 9)
    coll.guild.update(bot_prefix="!", atts_prefix="?", tts_voice_session_id="B")
    expected = deepcopy(coll.guild)
    with pytest.raises(ValueError, match="não podem ser iguais"):
        await db.set_guild_tts_defaults(GUILD, bot_prefix="?")
    assert len(coll.writes) == 1 and db.guild_cache[GUILD] == expected
    await assert_persisted(coll, expected)


@pytest.mark.parametrize("was_legacy", [False, True], ids=["now-needs-migration", "now-explicit"])
async def test_modal_recomputes_gtts_migration_after_conflict(was_legacy):
    coll = active()
    # No primeiro plano o gTTS herdado pode colidir com Edge.
    coll.guild["tts_prefix"] = "," if was_legacy else "~"
    db = await open_bot(coll)
    incoming = {"gtts_prefix": "&", "tts_prefix": "&"} if was_legacy else {"tts_prefix": ","}
    coll.before_update = lambda: coll.guild.update(incoming)
    ok, _, _ = await submit(db, GUILD, "bot")
    assert ok and len(coll.writes) == 2
    chosen = "&" if was_legacy else "."
    expected = dict(active().guild, bot_prefix="?", gtts_prefix=chosen, tts_prefix=chosen)
    assert db.guild_cache[GUILD] == expected
    await assert_persisted(coll, expected)


@pytest.mark.parametrize("source", ["gtts_prefix", "tts_prefix"])
async def test_new_gtts_choice_cannot_be_migrated_away_on_retry(source):
    coll = active()
    db = await open_bot(coll)
    expected = dict(deepcopy(coll.guild), **{source: "?"})
    coll.before_update = lambda: coll.guild.update(expected)
    ok, _, reason = await submit(db, GUILD, "bot", "?")
    assert not ok and "bot e gTTS não podem ser iguais" in reason
    assert len(coll.writes) == 1
    assert db.guild_cache[GUILD] == expected
    await assert_persisted(coll, expected)


async def test_gtts_replacement_uses_first_free_candidate_and_keeps_the_alias():
    coll = active()
    coll.guild.update(atts_prefix="!", teto_prefix=";", edge_prefix="~", tts_prefix=".")
    initial = deepcopy(coll.guild)
    db = await open_bot(coll)
    ok, _, _ = await submit(db, GUILD, "bot", ".")
    assert ok
    expected = dict(initial, bot_prefix=".", gtts_prefix="?", tts_prefix="?")
    await assert_persisted(coll, expected)
    ok, _, _ = await submit(db, GUILD, "gtts", "!")
    assert not ok
    await assert_persisted(coll, expected)
    ok, _, _ = await submit(db, GUILD, "gtts", "#")
    assert ok
    await assert_persisted(coll, dict(expected, gtts_prefix="#", tts_prefix="#"))


@pytest.mark.parametrize("reverse", [False, True], ids=["typed-first", "legacy-first"])
async def test_inherited_prefix_from_read_only_legacy_is_used_unless_masked(reverse):
    coll = active()
    legacy = {"guild_id": GUILD, "tts_prefix": "~", "bot_prefix": "!"}
    coll.docs.append(deepcopy(legacy))
    if reverse:
        coll.docs.reverse()
    db = await open_bot(coll)
    with pytest.raises(ValueError, match="não podem ser iguais"):
        await db.set_guild_tts_defaults(GUILD, bot_prefix="~")
    assert not coll.writes
    # Nulo explícito no tipado faz gTTS voltar a ".". O legado não é copiado.
    coll.guild["gtts_prefix"] = None
    await db.set_guild_tts_defaults(GUILD, bot_prefix="~")
    assert coll.guild == dict(active().guild, gtts_prefix=None, bot_prefix="~")
    assert legacy in coll.docs
    fresh = await open_bot(coll, restart=True)
    assert db.guild_cache[GUILD] == fresh.guild_cache[GUILD] == {**legacy, **coll.guild}
    assert fresh.get_guild_tts_defaults(GUILD)["gtts_prefix"] == "."


@pytest.fixture(scope="module")
def mongo(tmp_path_factory):
    executable = os.environ.get("OSAKA_TEST_MONGOD")
    if not executable:
        pytest.skip("defina OSAKA_TEST_MONGOD para o executável local")
    from verify_rust_tts_guild_mongo import SettingsDB, disposable_server

    with disposable_server(str(Path(executable).resolve(strict=True)), tmp_path_factory.mktemp("prefixes")) as uri:
        yield SettingsDB, uri


@pytest.fixture
def clients(mongo, request):
    db_type, uri = mongo
    bot, peer = (db_type(uri, "lab", request.node.name) for _ in range(2))
    try:
        yield bot, peer
    finally:
        bot.client.close()
        peer.client.close()


@pytest.mark.parametrize("attrs", [{"user_id": None}, {"type": None}, {"type": ""}, {"user_id": 42}],
                         ids=["null-user", "null-type", "empty-type", "profile"])
async def test_mongo_inherited_prefix_agrees_with_restart(clients, attrs):
    bot, peer = clients
    typed = dict(KEY, bot_prefix="!")
    legacy = dict(attrs, guild_id=GUILD, atts_prefix="?")
    await peer.coll.insert_many([dict(typed), dict(legacy)])
    await bot.load_cache()
    profile = attrs.get("user_id") is not None
    ok, _, _ = await submit(bot, GUILD, "bot")
    assert ok is profile
    if profile:
        typed["bot_prefix"] = "?"
    await peer.load_cache()
    assert peer.guild_cache[GUILD] == bot.guild_cache[GUILD] == await bot.reload_guild_cache(GUILD)
    assert peer.get_guild_tts_defaults(GUILD)["atts_prefix"] == ("%" if profile else "?")
    assert await peer.coll.find_one(KEY, {"_id": 0}) == typed
    assert await peer.coll.count_documents(legacy) == 1


@pytest.mark.parametrize("field", RAW)
@pytest.mark.parametrize("change", ["now-null", "now-absent", "now-used"])
async def test_mongo_guard_distinguishes_missing_from_null(clients, field, change):
    bot, peer = clients
    initial = dict(KEY, dashboard_revision=7)
    if change != "now-null":
        initial[field] = None
    if field == "gtts_prefix":
        initial["tts_prefix"] = "~"
    expected = dict(initial)
    if change == "now-absent":
        del expected[field]
        edit = {"$unset": {field: ""}}
    else:
        expected[field] = "?" if change == "now-used" else None
        edit = {"$set": {field: expected[field]}}
    await peer.coll.insert_one(dict(initial))
    matches = []
    write = bot.coll.update_one

    async def toggle(*args, **kwargs):
        if not matches:
            assert (await peer.coll.update_one(KEY, edit)).matched_count == 1
        result = await write(*args, **kwargs)
        matches.append(result.matched_count)
        return result

    requested = "atts_prefix" if field == "bot_prefix" else "bot_prefix"
    with patch.object(bot.coll, "update_one", toggle):
        if change == "now-used" or field == "gtts_prefix":
            # Remover gTTS expõe "~". Gravar nulo torna "." o efetivo.
            taken = {"now-used": "?", "now-absent": "~", "now-null": "."}[change]
            with pytest.raises(ValueError, match="não podem ser iguais"):
                await bot.set_guild_tts_defaults(GUILD, **{requested: taken})
            assert matches == [0]
        else:
            await bot.set_guild_tts_defaults(GUILD, **{requested: "?"})
            assert matches == [0, 1]
            expected[requested] = "?"
    assert bot.guild_cache[GUILD] == await peer.reload_guild_cache(GUILD) == expected


@pytest.mark.parametrize("old", ["%", None], ids=["text", "null"])
async def test_mongo_array_containing_previous_scalar_cannot_match_a_mixed_edit(clients, old):
    bot, peer = clients
    initial = dict(active().guild, atts_prefix=old)
    await peer.coll.insert_one(dict(initial))
    write = bot.coll.update_one

    async def replace(*args, **kwargs):
        # No Mongo, a igualdade escalar também pode casar com um item do vetor.
        bot.coll.update_one = write
        assert (await peer.coll.update_one(KEY, {"$set": {"atts_prefix": [old]}})).matched_count == 1
        result = await write(*args, **kwargs)
        assert result.matched_count == 0
        return result

    bot.coll.update_one = replace
    with pytest.raises(ValueError, match="texto"):
        await bot.set_guild_tts_defaults(GUILD, bot_prefix="?", enabled=False, voice=VOICE)
    assert bot.guild_cache[GUILD] == await peer.reload_guild_cache(GUILD) == dict(initial, atts_prefix=[old])


@pytest.mark.parametrize("collision", [True, False], ids=["collision", "compatible"])
@pytest.mark.parametrize("duplicate", [False, True], ids=["matched", "duplicate-key"])
async def test_first_typed_write_replans_after_concurrent_creation(clients, collision, duplicate):
    from pymongo.errors import DuplicateKeyError

    bot, peer = clients
    await bot._ensure_indexes()
    indexes = await peer.coll.index_information()
    assert indexes["guild_id_1_type_1"]["unique"] and indexes["guild_id_1_user_id_1_type_1"]["unique"]
    first = dict(active().guild, atts_prefix="?" if collision else "+")
    write = bot.coll.update_one

    async def create(*args, **kwargs):
        bot.coll.update_one = write
        await peer.coll.insert_one(dict(first))
        if duplicate:
            # O índice pode devolver E11000 em vez de casar a linha recém-criada.
            raise DuplicateKeyError("criada em paralelo", code=11000)
        return await write(*args, **kwargs)

    bot.coll.update_one = create
    if collision:
        with pytest.raises(ValueError, match="não podem ser iguais"):
            await bot.set_guild_tts_defaults(GUILD, bot_prefix="?")
    else:
        await bot.set_guild_tts_defaults(GUILD, bot_prefix="?")
    expected = first if collision else dict(first, bot_prefix="?")
    assert await peer.coll.count_documents(KEY) == 1
    assert bot.guild_cache[GUILD] == await peer.reload_guild_cache(GUILD) == expected


@pytest.mark.parametrize("atts", ["?", "+"], ids=["collision", "compatible"])
async def test_two_new_writers_materialize_only_one_guild(clients, atts):
    bot, peer = clients
    await bot._ensure_indexes()
    barrier = asyncio.Barrier(2)

    async def first(db, field, value):
        write = db.coll.update_one

        async def together(*args, **kwargs):
            db.coll.update_one = write
            await asyncio.wait_for(barrier.wait(), 5)
            return await write(*args, **kwargs)

        db.coll.update_one = together
        try:
            await db.set_guild_tts_defaults(GUILD, **{field: value})
        except ValueError as exc:
            assert "não podem ser iguais" in str(exc)
            return {}
        return {field: value}

    a, b = await asyncio.gather(first(bot, "bot_prefix", "?"), first(peer, "atts_prefix", atts))
    assert len(a | b) == (1 if atts == "?" else 2)
    assert await peer.coll.count_documents(KEY) == 1
    assert await peer.reload_guild_cache(GUILD) == {**KEY, **a, **b}
