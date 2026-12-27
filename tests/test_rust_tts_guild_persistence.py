"""03D. A suíte original de 40 casos permanece em test_rust_tts_guild_writes."""
from copy import deepcopy
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_rust_tts_guild_writes import (
    Collection, GUILD, OTHER, ROOT, VOICE, cargo_target, modal, open_bot, publish, seven,
)

pytestmark = pytest.mark.asyncio


async def check_first_frame(tmp_path, cargo_target, initial, observed, revision, confirmed=None):
    """Reproduzir somente as leituras disponíveis, sem injetar o corte no modelo."""
    suite = json.loads((ROOT / "tests/fixtures/rust-migration/v1/voice.json").read_text(encoding="utf8"))
    assert int(suite["guild_id"]) == GUILD
    suite["initial"].update(initial)
    events = [{"event": "prepared", "token": 2}]
    if confirmed is not None:
        events.append({"event": "observe", **confirmed})
    events.extend([
        {"event": "observe", **observed},
        {"event": "finished", "id": "A"},
        {"event": "try_first_frame", "id": "B"},
    ])
    for seq, event in enumerate(events, 1):
        event.update(seq=seq, at_ms=seq)
    cut = revision >= 8
    suite["cases"] = [{
        "id": "remembered-channel",
        "events": events,
        "expect": {
            "finished_once": ["A"], "starts_B": int(not cut), "suspended": False,
            "tts_revision": 9 if cut else 7,
        },
    }, {
        "id": "discard",
        "events": events,
        "expect": {"discarded_once": ["B", "C"] if cut else []},
    }]
    trace = tmp_path / "voice.json"
    trace.write_text(json.dumps(suite), encoding="utf8")
    result = subprocess.run(
        ["cargo", "run", "--locked", "--offline", "--quiet", "--target-dir", str(cargo_target),
         "-p", "osaka-tts", "--example", "voice", "--", str(trace)],
        cwd=ROOT, capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["remembered-channel ok", "discard ok"]


CHANNEL = 234567890123456789


async def check_channel_after_restart(coll, expected):
    new = await open_bot(coll, restart=True)
    channel = expected.get("tts_voice_channel_id", 0)
    assert new.get_tts_voice_channel_id(GUILD) == channel
    assert new.iter_tts_voice_channel_ids() == ({GUILD: channel} if channel else {})
    assert new.guild_cache[OTHER] == seven(OTHER)
    assert new.user_cache[GUILD, 41]["tts_enabled"] is False
    assert new.guild_cache[GUILD] == await new.reload_guild_cache(GUILD) == expected
    assert coll.guild == expected, coll.writes


async def test_manual_leave_forgets_the_channel_even_without_another_writer():
    coll = Collection()
    db = await open_bot(coll)
    await db.set_tts_voice_channel_id(GUILD, CHANNEL)
    channel, token = db.get_tts_voice_session(GUILD)
    assert channel == CHANNEL and token
    await check_channel_after_restart(coll, dict(seven(), tts_voice_channel_id=CHANNEL,
                                                 tts_voice_session_id=token))

    # Caminho persistente de _clear_remembered_voice_channel em uma guild tipada.
    before = len(coll.writes)
    await db.set_tts_voice_channel_id(GUILD, None)
    assert db.get_tts_voice_channel_id(GUILD) == 0
    assert GUILD not in db.iter_tts_voice_channel_ids()
    # O zero impede que um documento legado tardio reintroduza o canal.
    await check_channel_after_restart(coll, dict(seven(), tts_voice_channel_id=0))
    assert "tts_voice_session_id" not in coll.guild
    assert any(update.get("$set", {}).get("tts_voice_channel_id") == 0
               and "tts_voice_session_id" in update.get("$unset", {})
               for _, update, _ in coll.writes[before:])


@pytest.mark.parametrize("leave_first", [False, True], ids=["voice-first", "leave-first"])
async def test_manual_leave_and_voice_edit_from_independent_caches(leave_first):
    coll = Collection()
    coll.guild["tts_voice_channel_id"] = CHANNEL
    session, settings = await open_bot(coll), await open_bot(coll)
    if leave_first:
        await session.set_tts_voice_channel_id(GUILD, None)
    await settings.set_guild_tts_defaults(GUILD, voice=VOICE)
    if not leave_first:
        await session.set_tts_voice_channel_id(GUILD, None)
    expected = dict(seven(), tts_voice_channel_id=0)
    expected["tts_defaults"]["voice"] = VOICE
    await check_channel_after_restart(coll, expected)


@pytest.mark.parametrize("leave", [False, True], ids=["remember", "leave"])
async def test_lost_channel_reply_then_repeat_keeps_the_intervening_cut(leave):
    coll = Collection()
    if leave:
        coll.guild["tts_voice_channel_id"] = CHANNEL
    db = await open_bot(coll)
    target = None if leave else CHANNEL
    # Reentregar a mesma operação, sem criar uma reconexão artificial.
    args = {"expected_session": db.get_tts_voice_session(GUILD)} if leave else {"session_id": "original"}
    coll.timeout = "after"
    with pytest.raises(TimeoutError):
        await db.set_tts_voice_channel_id(GUILD, target, **args)
    persisted = deepcopy(coll.guild)
    publish(coll, 10)
    confirmed = deepcopy(coll.guild)
    await db.set_tts_voice_channel_id(GUILD, target, **args)
    assert persisted == (dict(seven(), tts_voice_channel_id=0) if leave else
                         dict(seven(), tts_voice_channel_id=CHANNEL, tts_voice_session_id="original"))
    assert coll.birthday["announce_hour"] == 10
    await check_channel_after_restart(coll, confirmed)


@pytest.mark.parametrize("leave", [False, True], ids=["remember", "leave"])
async def test_failed_channel_write_cannot_leak_into_a_prefix_edit(leave):
    coll = Collection()
    if leave:
        coll.guild["tts_voice_channel_id"] = CHANNEL
    db = await open_bot(coll)
    original = deepcopy(coll.guild)
    coll.timeout = "before"
    with pytest.raises(TimeoutError):
        await db.set_tts_voice_channel_id(GUILD, None if leave else CHANNEL)
    assert coll.guild == original
    cached = db.get_tts_voice_channel_id(GUILD)
    await db.set_guild_tts_defaults(GUILD, bot_prefix="!")
    await check_channel_after_restart(coll, dict(original, bot_prefix="!"))
    assert cached == (CHANNEL if leave else 0)


@pytest.mark.parametrize("revision, leave_first, seen", [
    pytest.param(7, False, False, id="no-cut"),
    pytest.param(9, True, False, id="leave-before-panel"),
    pytest.param(9, False, False, id="leave-after-panel"),
    pytest.param(10, False, False, id="leave-after-birthday"),
    pytest.param(10, False, True, id="queue-saw-cut"),
])
async def test_restarted_channel_writer_and_reserved_b(tmp_path, cargo_target, revision, leave_first, seen):
    # Isolar a decisão da fila diante do documento. A limpeza local de uma
    # desconexão é uma ação separada e não faz parte deste replay.
    coll = Collection()
    coll.guild["tts_voice_channel_id"] = CHANNEL
    db = await open_bot(coll)
    initial = deepcopy(coll.guild)
    if leave_first:
        await db.set_tts_voice_channel_id(GUILD, None)
    publish(coll, revision)
    confirmed = deepcopy(coll.guild)
    if not leave_first:
        await db.set_tts_voice_channel_id(GUILD, None)
    observed = (await open_bot(coll, restart=True)).guild_cache[GUILD]
    await check_first_frame(tmp_path, cargo_target, initial, observed, revision,
                            confirmed if seen else None)


async def assert_tts_image(coll, db, *, enabled, revision, cut, birthday=None):
    stamps = {"tts": revision}
    if birthday is not None:
        stamps["birthday"] = birthday
    assert coll.guild["dashboard_revision"] == revision
    assert coll.guild["dashboard_section_revisions"] == stamps
    assert coll.guild["dashboard_changed_sections"] == ["tts"]
    assert coll.guild["tts_enabled"] is enabled
    assert coll.guild["tts_last_disabled_revision"] == cut
    assert db.get_guild_tts_defaults(GUILD)["enabled"] is enabled
    restarted = await open_bot(coll, restart=True)
    assert restarted.guild_cache[OTHER] == seven(OTHER)
    assert restarted.get_guild_tts_defaults(GUILD)["enabled"] is enabled
    assert restarted.guild_cache[GUILD] == await restarted.reload_guild_cache(GUILD)


@pytest.mark.parametrize("kick", [False, True], ids=["manage-only", "kick-only"])
async def test_discord_server_edit_rechecks_revision_after_birthday(kick):
    # Exercitar a fronteira do modal real com uma atualização sintética de servidor.
    coll = Collection()
    db = await open_bot(coll)
    coll.before_update = lambda: publish(coll, 10)
    permissions = SimpleNamespace(kick_members=kick, manage_guild=not kick, administrator=False)
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=GUILD),
        user=SimpleNamespace(id=42, guild_permissions=permissions),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    cog = SimpleNamespace(
        _get_db=lambda: db, _make_embed=lambda title, *a, **kw: title,
        _resolve_public_panel_message=lambda *a: (None, None),
        _resolve_panel_target_user=lambda *a, **kw: (42, "", False),
        _maybe_await=lambda result: result, _send_tts_notice=AsyncMock(),
        _announce_panel_change=AsyncMock(),
    )
    await modal.salvar_atualizacoes_modal_tts(
        cog, interaction, source_panel_message=None, server=True,
        updates={"enabled": False, "voice": VOICE}, success_title="TTS", success_description="Voz",
    )
    if not kick:
        interaction.response.send_message.assert_awaited_once()
        cog._announce_panel_change.assert_not_awaited()
        assert not coll.writes
        assert coll.docs == Collection().docs
        return

    interaction.response.send_message.assert_not_awaited()
    cog._announce_panel_change.assert_awaited_once()
    assert coll.before_update is None
    await assert_tts_image(coll, db, enabled=False, revision=11, cut=11, birthday=10)
    assert [q.get("dashboard_revision") for q, _, _ in coll.writes] == [7, 10]
    expected = Collection()
    publish(expected, 10)
    assert coll.docs[1:] == expected.docs[1:]
    assert coll.guild["tts_defaults"] == {"voice": VOICE, "rate": "+15%"}
    assert coll.guild["tts_access"] == expected.guild["tts_access"]


async def test_enable_after_concurrent_off_on_off_preserves_the_latest_cut():
    coll = Collection()
    publish(coll, 8)
    db = await open_bot(coll)

    def concurrent_disable():
        # O booleano volta ao mesmo valor. Só comparar o booleano perderia o corte 11.
        publish(coll, 10)
        coll.guild.update(dashboard_revision=11, dashboard_updated_at=111,
                          dashboard_changed_sections=["tts"], tts_enabled=False,
                          tts_last_disabled_revision=11)
        coll.guild["dashboard_section_revisions"]["tts"] = 11
        coll.guild["tts_defaults"]["voice"] = VOICE

    coll.before_update = concurrent_disable
    await db.set_guild_tts_defaults(GUILD, enabled=True)
    assert coll.before_update is None
    await assert_tts_image(coll, db, enabled=True, revision=12, cut=11, birthday=10)
    assert coll.guild["tts_defaults"] == {"voice": VOICE, "rate": "+15%"}
    assert coll.birthday["announce_hour"] == 10


async def test_lost_disable_reply_then_birthday_does_not_create_a_second_cut():
    coll = Collection()
    db = await open_bot(coll)
    coll.timeout = "after"
    with pytest.raises(TimeoutError):
        await db.set_guild_tts_defaults(GUILD, enabled=False)
    assert coll.guild["dashboard_revision"] == coll.guild["tts_last_disabled_revision"] == 8
    assert coll.guild["tts_enabled"] is False
    coll.guild.update(dashboard_revision=9, dashboard_changed_sections=["birthday"])
    coll.guild["dashboard_section_revisions"]["birthday"] = 9
    coll.birthday["announce_hour"] = 19
    others = deepcopy(coll.docs[1:])

    await db.set_guild_tts_defaults(GUILD, enabled=False)
    assert coll.guild["tts_enabled"] is False
    assert coll.guild["tts_last_disabled_revision"] == 8
    assert coll.guild["dashboard_section_revisions"]["birthday"] == 9
    revision = coll.guild["dashboard_revision"]
    assert revision in (9, 10)
    await db.set_guild_tts_defaults(GUILD, enabled=True)
    await assert_tts_image(coll, db, enabled=True, revision=revision + 1, cut=8, birthday=9)
    await db.set_guild_tts_defaults(GUILD, enabled=False)
    await assert_tts_image(coll, db, enabled=False, revision=revision + 2, cut=revision + 2, birthday=9)
    assert coll.docs[1:] == others


@pytest.mark.parametrize("birthday", [None, 10], ids=["unversioned", "birthday-only"])
async def test_effective_legacy_off_can_be_enabled_without_inventing_a_cut(birthday):
    coll = Collection()
    coll.guild.clear()
    coll.guild.update(type="guild", guild_id=GUILD, bot_prefix="!")
    if birthday:
        coll.guild.update(dashboard_revision=birthday, dashboard_changed_sections=["birthday"],
                          dashboard_section_revisions={"birthday": birthday})
    legacy = {"guild_id": GUILD, "tts_enabled": False, "tts_defaults": {"rate": "+5%"}}
    if birthday:
        # A marca antiga não pertence ao documento que publicou aniversário.
        legacy["tts_last_disabled_revision"] = 4
    coll.docs.append(deepcopy(legacy))
    db = await open_bot(coll)
    assert db.get_guild_tts_defaults(GUILD)["enabled"] is False

    await db.set_guild_tts_defaults(GUILD, enabled=True)
    revision = (birthday or 0) + 1
    await assert_tts_image(coll, db, enabled=True, revision=revision, cut=0, birthday=birthday)
    assert coll.docs[-1] == legacy
    assert db.get_guild_tts_defaults(GUILD)["rate"] == "+5%"
    assert db.get_guild_tts_defaults(GUILD)["bot_prefix"] == "!"


@pytest.mark.parametrize("reverse", [False, True], ids=["typed-first", "legacy-first"])
async def test_leave_masks_legacy_channel_on_both_reads(reverse):
    coll = Collection()
    legacy = {"guild_id": GUILD, "tts_voice_channel_id": CHANNEL}
    coll.docs.append(deepcopy(legacy))
    coll.guild["tts_voice_channel_id"] = CHANNEL + 1
    if reverse:
        coll.docs.reverse()
    db = await open_bot(coll)
    assert db.get_tts_voice_channel_id(GUILD) == CHANNEL + 1
    coll.before_update = lambda: publish(coll, 10)
    await db.set_tts_voice_channel_id(GUILD, None)
    assert legacy in coll.docs
    assert db.get_tts_voice_channel_id(GUILD) == 0
    assert coll.guild["tts_last_disabled_revision"] == 8
    assert coll.guild["dashboard_section_revisions"] == {"tts": 9, "birthday": 10}
    fresh = await open_bot(coll, restart=True)
    assert GUILD not in fresh.iter_tts_voice_channel_ids()
    await fresh.reload_guild_cache(GUILD)
    assert GUILD not in fresh.iter_tts_voice_channel_ids()


async def test_cold_cache_can_forget_current_channel_without_touching_old_dashboard():
    coll = Collection()
    coll.guild["tts_voice_channel_id"] = CHANNEL
    del coll.guild["dashboard_section_revisions"], coll.guild["tts_last_disabled_revision"]
    db = await open_bot(coll)
    db.guild_cache.clear()
    coll.guild.update(dashboard_revision=8, tts_enabled=False)
    expected = deepcopy(coll.guild)
    expected["tts_voice_channel_id"] = 0
    await db.set_tts_voice_channel_id(GUILD, None)
    await check_channel_after_restart(coll, expected)


@pytest.mark.parametrize("remove", [False, True], ids=["volume", "forget-bitrate"])
async def test_external_music_edit_from_old_snapshot_cannot_restore_voice_or_revision(remove):
    coll = Collection()
    coll.guild["tts_voice_channel_id"] = CHANNEL
    db = await open_bot(coll)
    draft = db._get_guild_doc(GUILD)
    other = await open_bot(coll)
    await other.set_tts_voice_channel_id(GUILD, None)
    publish(coll, 10)
    expected = deepcopy(coll.guild)
    if remove:
        # O escritor externo pediu a remoção, mesmo sem valor no seu cache.
        coll.guild["music_auto_bitrate"] = {"value": 64}
        draft.pop("music_auto_bitrate", None)
    else:
        draft["music_volume"] = expected["music_volume"] = 0.5
        assert "music_volume" not in db.guild_cache[GUILD]
    await db._save_guild_doc(GUILD, draft)
    await check_channel_after_restart(coll, expected)


async def test_first_typed_voice_conflicts_with_concurrent_typed_defaults():
    coll = Collection()
    del coll.guild["tts_defaults"]
    coll.docs.append({"guild_id": GUILD, "tts_defaults": {"rate": "+5%"}})
    db = await open_bot(coll)
    coll.before_update = lambda: coll.guild.update(tts_defaults={"rate": "+20%"})
    await db.set_guild_tts_defaults(GUILD, voice=VOICE)
    assert coll.guild["tts_defaults"] == {"voice": VOICE, "rate": "+20%"}
    assert coll.docs[-1]["tts_defaults"] == {"rate": "+5%"}


@pytest.mark.parametrize("remove", [False, True], ids=["set", "unset"])
async def test_edit_one_nested_legacy_key_preserves_siblings(remove):
    coll = Collection()
    records = {"dj": {"6:7": {"value": 1}, "8:9": {"value": 2}}}
    coll.docs.append({"guild_id": GUILD, "gincana_timed_effects": deepcopy(records)})
    db = await open_bot(coll)
    if remove:
        await db.remove_gincana_timed_effect(GUILD, "dj", "6:7")
    else:
        await db.set_gincana_timed_effect(GUILD, "dj", "6:7", {"value": 3})
    fresh = await open_bot(coll, restart=True)
    expected = {"8:9": {"value": 2}}
    if not remove:
        expected["6:7"] = {"value": 3}
    assert fresh.guild_cache[GUILD]["gincana_timed_effects"]["dj"] == expected
    assert coll.docs[-1]["gincana_timed_effects"] == records


@pytest.mark.parametrize("missing", ["tts_enabled", "tts_last_disabled_revision"])
async def test_partial_versioned_tts_cannot_borrow_legacy_field(missing):
    coll = Collection()
    publish(coll, 10)
    del coll.guild[missing]
    coll.docs.append({"guild_id": GUILD, "tts_enabled": True, "tts_last_disabled_revision": 0})
    db = await open_bot(coll)
    before = deepcopy(coll.docs)
    with pytest.raises(ValueError):
        await db.set_guild_tts_defaults(GUILD, voice=VOICE, enabled=False)
    assert not coll.writes
    assert coll.docs == before


async def test_revision_on_a_different_document_requires_reconciliation():
    coll = Collection()
    legacy = seven()
    del legacy["type"]
    coll.docs.append(legacy)
    coll.guild.clear()
    coll.guild.update(type="guild", guild_id=GUILD, bot_prefix="?")
    db = await open_bot(coll)
    with pytest.raises(ValueError):
        await db.set_guild_tts_defaults(GUILD, enabled=False)
    assert not coll.writes


async def test_conflict_exhaustion_does_not_report_success_or_change_cache():
    coll = Collection()
    db = await open_bot(coll)

    def another_birthday():
        revision = coll.guild["dashboard_revision"] + 1
        coll.guild.update(dashboard_revision=revision, dashboard_changed_sections=["birthday"])
        coll.guild["dashboard_section_revisions"]["birthday"] = revision
        coll.before_update = another_birthday

    coll.before_update = another_birthday
    with pytest.raises(RuntimeError, match="Conflito"):
        await db.set_guild_tts_defaults(GUILD, enabled=False)
    assert len(coll.writes) > 1
    assert db.guild_cache[GUILD] == seven()
    assert coll.guild["tts_enabled"] is True
    assert coll.guild["tts_last_disabled_revision"] == 0


async def test_concurrent_boolean_change_without_revision_is_not_a_new_disable():
    coll = Collection()
    db = await open_bot(coll)
    coll.before_update = lambda: coll.guild.update(tts_enabled=False)
    await db.set_guild_tts_defaults(GUILD, enabled=False)
    assert coll.guild == dict(seven(), tts_enabled=False)
    assert db.get_guild_tts_defaults(GUILD)["enabled"] is False


@pytest.mark.parametrize("stamps", [
    {"tts": 9}, {"tts": 9, "general": 10},
    {"tts": 9, "birthday": 10, " ": 3},
    {"tts": 9, "general": 10, "birthday": 3},
])
async def test_partial_map_cannot_be_replaced_by_a_later_tts_revision(stamps):
    coll = Collection()
    db = await open_bot(coll)
    publish(coll, 10)
    coll.guild["dashboard_section_revisions"] = stamps
    with pytest.raises(ValueError):
        await db.set_guild_tts_defaults(GUILD, enabled=False)
    assert not coll.writes
